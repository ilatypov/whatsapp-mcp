package main

import (
	"context"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"math"
	"math/rand"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"syscall"
	"time"

	_ "github.com/mattn/go-sqlite3"
	"github.com/mdp/qrterminal"

	"bytes"

	"go.mau.fi/whatsmeow"
	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

// Message represents a chat message for our client
type Message struct {
	Time      time.Time
	Sender    string
	Content   string
	IsFromMe  bool
	MediaType string
	Filename  string
}

// Database handler for storing message history
type MessageStore struct {
	db *sql.DB
}

// Initialize message store
func NewMessageStore() (*MessageStore, error) {
	// Create directory for database if it doesn't exist
	if err := os.MkdirAll("store", 0755); err != nil {
		return nil, fmt.Errorf("failed to create store directory: %v", err)
	}

	// Open SQLite database for messages
	db, err := sql.Open("sqlite3", "file:store/messages.db?_foreign_keys=on")
	if err != nil {
		return nil, fmt.Errorf("failed to open message database: %v", err)
	}

	// Create tables if they don't exist
	_, err = db.Exec(`
		CREATE TABLE IF NOT EXISTS chats (
			jid TEXT PRIMARY KEY,
			name TEXT,
			last_message_time TIMESTAMP
		);
		
		CREATE TABLE IF NOT EXISTS messages (
			id TEXT,
			chat_jid TEXT,
			sender TEXT,
			content TEXT,
			timestamp TIMESTAMP,
			is_from_me BOOLEAN,
			media_type TEXT,
			filename TEXT,
			url TEXT,
			media_key BLOB,
			file_sha256 BLOB,
			file_enc_sha256 BLOB,
			file_length INTEGER,
			quoted_message_id TEXT,
			direct_path TEXT,
			edited_at TIMESTAMP,
			deleted_at TIMESTAMP,
			PRIMARY KEY (id, chat_jid),
			FOREIGN KEY (chat_jid) REFERENCES chats(jid)
		);

		-- Tracks "AI reply X answered question Y", populated when /api/send is
		-- called with reply_to_message_id set. Lets a watcher that just saw
		-- question Y's deleted_at get set look up whether it ever answered it,
		-- and with which of its own message IDs, so it can revoke that reply
		-- in turn. Survives watcher restarts since it lives in this DB, not
		-- watcher-process memory.
		CREATE TABLE IF NOT EXISTS ai_reply_links (
			reply_id TEXT,
			chat_jid TEXT,
			question_id TEXT,
			created_at TIMESTAMP,
			PRIMARY KEY (reply_id, chat_jid)
		);
		CREATE INDEX IF NOT EXISTS idx_ai_reply_links_question
			ON ai_reply_links (question_id, chat_jid);

		-- One row per (message, reactor): the emoji each person currently has
		-- on a message. Written with INSERT OR REPLACE so the rowid moves on
		-- every change, which is what watchers poll by; a removed reaction is
		-- kept with emoji '' rather than deleted, so a poller sees the removal
		-- too. by_bridge marks reactions this bridge sent through /api/react,
		-- so a watcher can tell its own reactions from the user's.
		CREATE TABLE IF NOT EXISTS reactions (
			message_id TEXT,
			chat_jid TEXT,
			sender TEXT,
			emoji TEXT,
			timestamp TIMESTAMP,
			is_from_me BOOLEAN,
			by_bridge BOOLEAN DEFAULT 0,
			PRIMARY KEY (message_id, chat_jid, sender)
		);
	`)
	if err != nil {
		db.Close()
		return nil, fmt.Errorf("failed to create tables: %v", err)
	}

	// Migrate older databases that predate these columns.
	for _, stmt := range []string{
		`ALTER TABLE messages ADD COLUMN quoted_message_id TEXT`,
		`ALTER TABLE messages ADD COLUMN direct_path TEXT`,
		`ALTER TABLE messages ADD COLUMN edited_at TIMESTAMP`,
		`ALTER TABLE messages ADD COLUMN deleted_at TIMESTAMP`,
	} {
		if _, err := db.Exec(stmt); err != nil {
			if !strings.Contains(err.Error(), "duplicate column") {
				db.Close()
				return nil, fmt.Errorf("failed to migrate messages table: %v", err)
			}
		}
	}

	return &MessageStore{db: db}, nil
}

// Close the database connection
func (store *MessageStore) Close() error {
	return store.db.Close()
}

// Store a chat in the database
func (store *MessageStore) StoreChat(jid, name string, lastMessageTime time.Time) error {
	_, err := store.db.Exec(
		"INSERT OR REPLACE INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)",
		jid, name, lastMessageTime,
	)
	return err
}

// Store a message in the database
func (store *MessageStore) StoreMessage(id, chatJID, sender, content string, timestamp time.Time, isFromMe bool,
	mediaType, filename, url, directPath string, mediaKey, fileSHA256, fileEncSHA256 []byte, fileLength uint64, quotedMessageID string) error {
	// Only store if there's actual content or media
	if content == "" && mediaType == "" {
		return nil
	}

	_, err := store.db.Exec(
		`INSERT OR REPLACE INTO messages
		(id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename, url, media_key, file_sha256, file_enc_sha256, file_length, quoted_message_id, direct_path)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
		id, chatJID, sender, content, timestamp, isFromMe, mediaType, filename, url, mediaKey, fileSHA256, fileEncSHA256, fileLength, quotedMessageID, directPath,
	)
	return err
}

// Get the current content of a message, if it exists. Used to detect live
// edits: whatsmeow unwraps MESSAGE_EDIT protocol messages before dispatching
// events.Message, reusing the original message's ID and presenting the new
// text as if it were an ordinary message, so callers can't detect an edit by
// inspecting the message itself and must instead check whether an entry with
// this ID already exists.
func (store *MessageStore) GetMessageContent(id, chatJID string) (content string, found bool, err error) {
	err = store.db.QueryRow(
		"SELECT content FROM messages WHERE id = ? AND chat_jid = ?",
		id, chatJID,
	).Scan(&content)
	if err == sql.ErrNoRows {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	return content, true, nil
}

// A stored message's attribution and text, for quoting it in an outgoing
// reply -- see buildQuoteContext. The quoted_message_id comes back too, so
// an edit of one of our own replies can rebuild the quote it was sent with
// instead of dropping it (see /api/edit).
func (store *MessageStore) GetMessageForQuote(id, chatJID string) (sender, content, mediaType, quotedID string, isFromMe, found bool, err error) {
	err = store.db.QueryRow(
		`SELECT sender, content, COALESCE(media_type, ''), COALESCE(quoted_message_id, ''), is_from_me
		FROM messages WHERE id = ? AND chat_jid = ?`,
		id, chatJID,
	).Scan(&sender, &content, &mediaType, &quotedID, &isFromMe)
	if err == sql.ErrNoRows {
		return "", "", "", "", false, false, nil
	}
	if err != nil {
		return "", "", "", "", false, false, err
	}
	return sender, content, mediaType, quotedID, isFromMe, true, nil
}

// Update the content of an existing message in place. WhatsApp delivers an
// edit as a new event wrapping a ProtocolMessage that references the
// original message's ID rather than as an update to the original message, so
// callers that detect an edit should call this instead of StoreMessage to
// avoid inserting a duplicate row. The edited_at timestamp is recorded so
// readers can tell the content was changed after it was first sent.
func (store *MessageStore) UpdateMessageContent(id, chatJID, newContent string, editedAt time.Time) error {
	result, err := store.db.Exec(
		"UPDATE messages SET content = ?, edited_at = ? WHERE id = ? AND chat_jid = ?",
		newContent, editedAt, id, chatJID,
	)
	if err != nil {
		return err
	}

	rowsAffected, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if rowsAffected == 0 {
		return fmt.Errorf("no message found with id %s in chat %s to update", id, chatJID)
	}

	return nil
}

// Mark a message as deleted (WhatsApp "delete for everyone", delivered as a
// ProtocolMessage of type REVOKE -- see extractRevokeInfo). The row is kept
// rather than removed so callers -- e.g. a watcher that already replied to
// this message -- can still look up what deleted_at is set to know a reply
// is now stale and act on it (such as revoking their own reply in turn).
func (store *MessageStore) MarkMessageDeleted(id, chatJID string, deletedAt time.Time) error {
	result, err := store.db.Exec(
		"UPDATE messages SET deleted_at = ? WHERE id = ? AND chat_jid = ?",
		deletedAt, id, chatJID,
	)
	if err != nil {
		return err
	}

	rowsAffected, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if rowsAffected == 0 {
		return fmt.Errorf("no message found with id %s in chat %s to mark deleted", id, chatJID)
	}

	return nil
}

// Record that an AI-sent reply answered a given question message, so that if
// the question later gets deleted (see MarkMessageDeleted) a watcher can look
// up its own reply and revoke it in turn. Called from the /api/send handler
// when the request includes reply_to_message_id.
func (store *MessageStore) RecordAIReplyLink(replyID, questionID, chatJID string, createdAt time.Time) error {
	_, err := store.db.Exec(
		"INSERT OR REPLACE INTO ai_reply_links (reply_id, chat_jid, question_id, created_at) VALUES (?, ?, ?, ?)",
		replyID, chatJID, questionID, createdAt,
	)
	return err
}

// Look up whether an AI reply was ever recorded for the given question
// message in the given chat, and if so, its message ID. There can in theory
// be more than one (e.g. a watcher replying more than once to the same
// question); the most recently recorded one is returned.
func (store *MessageStore) GetAIReplyForQuestion(questionID, chatJID string) (replyID string, found bool, err error) {
	err = store.db.QueryRow(
		"SELECT reply_id FROM ai_reply_links WHERE question_id = ? AND chat_jid = ? ORDER BY created_at DESC LIMIT 1",
		questionID, chatJID,
	).Scan(&replyID)
	if err == sql.ErrNoRows {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	return replyID, true, nil
}

// Record a reaction, or its removal (emoji ""). A reaction that arrives as a
// message event keeps the by_bridge mark of a row the bridge itself wrote with
// the same emoji, so an echo of our own reaction is not mistaken for the
// user's.
func (store *MessageStore) StoreReaction(messageID, chatJID, sender, emoji string, timestamp time.Time, isFromMe, byBridge bool) error {
	_, err := store.db.Exec(
		`INSERT OR REPLACE INTO reactions (message_id, chat_jid, sender, emoji, timestamp, is_from_me, by_bridge)
		 VALUES (?, ?, ?, ?, ?, ?, ? OR COALESCE((SELECT by_bridge FROM reactions WHERE message_id = ? AND chat_jid = ? AND sender = ? AND emoji = ?), 0))`,
		messageID, chatJID, sender, emoji, timestamp, isFromMe, byBridge,
		messageID, chatJID, sender, emoji,
	)
	return err
}

// Get messages from a chat
// Oldest stored message for a chat. This is the anchor an on-demand history
// request has to name: the phone replies with the messages immediately before
// it, so walking further back means re-reading this after each chunk lands.
func (store *MessageStore) GetOldestMessage(chatJID string) (id string, isFromMe bool, timestamp time.Time, found bool, err error) {
	err = store.db.QueryRow(
		"SELECT id, is_from_me, timestamp FROM messages WHERE chat_jid = ? ORDER BY timestamp ASC LIMIT 1",
		chatJID,
	).Scan(&id, &isFromMe, &timestamp)
	if err == sql.ErrNoRows {
		return "", false, time.Time{}, false, nil
	}
	if err != nil {
		return "", false, time.Time{}, false, err
	}
	return id, isFromMe, timestamp, true, nil
}

func (store *MessageStore) GetMessages(chatJID string, limit int) ([]Message, error) {
	rows, err := store.db.Query(
		"SELECT sender, content, timestamp, is_from_me, media_type, filename FROM messages WHERE chat_jid = ? ORDER BY timestamp DESC LIMIT ?",
		chatJID, limit,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var messages []Message
	for rows.Next() {
		var msg Message
		var timestamp time.Time
		err := rows.Scan(&msg.Sender, &msg.Content, &timestamp, &msg.IsFromMe, &msg.MediaType, &msg.Filename)
		if err != nil {
			return nil, err
		}
		msg.Time = timestamp
		messages = append(messages, msg)
	}

	return messages, nil
}

// Get all chats
func (store *MessageStore) GetChats() (map[string]time.Time, error) {
	rows, err := store.db.Query("SELECT jid, last_message_time FROM chats ORDER BY last_message_time DESC")
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	chats := make(map[string]time.Time)
	for rows.Next() {
		var jid string
		var lastMessageTime time.Time
		err := rows.Scan(&jid, &lastMessageTime)
		if err != nil {
			return nil, err
		}
		chats[jid] = lastMessageTime
	}

	return chats, nil
}

// Extract text content from a message
func extractTextContent(msg *waProto.Message) string {
	if msg == nil {
		return ""
	}

	// Try to get text content
	if text := msg.GetConversation(); text != "" {
		return text
	} else if extendedText := msg.GetExtendedTextMessage(); extendedText != nil {
		return extendedText.GetText()
	}

	// A photo/video/document sent with a caption carries the user's words in
	// the caption field, not in Conversation -- without this, "look at this,
	// what is it?" attached to a screenshot arrives as an empty message and
	// anything reading the store sees media with no question attached.
	return extractMediaCaption(msg)
}

// Extract the caption attached to a media message, if any.
func extractMediaCaption(msg *waProto.Message) string {
	if msg == nil {
		return ""
	}
	if img := msg.GetImageMessage(); img != nil {
		return img.GetCaption()
	}
	if vid := msg.GetVideoMessage(); vid != nil {
		return vid.GetCaption()
	}
	if doc := msg.GetDocumentMessage(); doc != nil {
		return doc.GetCaption()
	}
	return ""
}

// SendMessageResponse represents the response for the send message API
type SendMessageResponse struct {
	Success   bool   `json:"success"`
	Message   string `json:"message"`
	MessageID string `json:"message_id,omitempty"`
}

// SendMessageRequest represents the request body for the send message API
type SendMessageRequest struct {
	Recipient string `json:"recipient"`
	Message   string `json:"message"`
	MediaPath string `json:"media_path,omitempty"`
	// Optional: send the video at MediaPath the way WhatsApp sends a GIF --
	// autoplaying, silent, looping forever, with no tap to start. WhatsApp
	// has no animated-image message type, so this is a flag on a short
	// video rather than anything to do with the .gif format; an actual .gif
	// file arrives as a still image however it is flagged.
	GifPlayback bool `json:"gif_playback,omitempty"`
	// Optional: the message ID of the question this message answers. When
	// set, two things happen. The message goes out as a WhatsApp reply,
	// quoting that question in the chat (see buildQuoteContext), and the
	// bridge records reply -> question in ai_reply_links so that if the
	// question later gets deleted, a watcher can look up and revoke its
	// own reply (see MessageStore.RecordAIReplyLink / GetAIReplyForQuestion).
	ReplyToMessageID string `json:"reply_to_message_id,omitempty"`
}

// RevokeMessageRequest represents the request body for the revoke (delete
// for everyone) API.
type RevokeMessageRequest struct {
	Recipient string `json:"recipient"`
	MessageID string `json:"message_id"`
}

// ReactRequest is the body of /api/react: put emoji on message_id in the
// recipient chat, or take our reaction off it when emoji is empty.
type ReactRequest struct {
	Recipient string `json:"recipient"`
	MessageID string `json:"message_id"`
	Emoji     string `json:"emoji"`
}

// RevokeMessageResponse represents the response for the revoke API.
type RevokeMessageResponse struct {
	Success bool   `json:"success"`
	Message string `json:"message"`
}

// EditMessageRequest represents the request body for the edit API -- used to
// replace the content of a message we previously sent (e.g. an AI reply,
// when the question it answered was itself edited to something different).
// WhatsApp edits only work on messages the sending account itself sent.
type EditMessageRequest struct {
	Recipient string `json:"recipient"`
	MessageID string `json:"message_id"`
	Message   string `json:"message"`
}

// EditMessageResponse represents the response for the edit API.
type EditMessageResponse struct {
	Success bool   `json:"success"`
	Message string `json:"message"`
}

// HistoryBackfillRequest asks the primary device for the messages immediately
// before the oldest one already stored for a chat. The sync WhatsApp pushes at
// pairing time only reaches a few months back; everything older stays on the
// phone until it is requested a chunk at a time.
type HistoryBackfillRequest struct {
	ChatJID string `json:"chat_jid"`
	Count   int    `json:"count,omitempty"`
}

// HistoryBackfillResponse reports which message the request was anchored on.
// The messages themselves arrive later, asynchronously, as a history sync.
type HistoryBackfillResponse struct {
	Success    bool   `json:"success"`
	Message    string `json:"message"`
	AnchorID   string `json:"anchor_id,omitempty"`
	AnchorTime string `json:"anchor_time,omitempty"`
	Count      int    `json:"count,omitempty"`
}

// What an upload left us holding: the pointers WhatsApp hands back when a
// file goes up, kept so the outgoing row can record them. Without them a
// message we sent ourselves is only a filename in the store, and its caption
// cannot be edited later without replacing the file with plain text.
type sentMedia struct {
	URL           string
	DirectPath    string
	MediaKey      []byte
	FileSHA256    []byte
	FileEncSHA256 []byte
	FileLength    uint64
}

// The mime type a file's extension implies, mirroring the switch inside
// sendWhatsAppMessage. The store keeps a sent file's name but not its mime
// type, and rebuilding a media message for a caption edit needs one.
func mimeForFilename(name string) string {
	switch strings.ToLower(strings.TrimPrefix(filepath.Ext(name), ".")) {
	case "jpg", "jpeg":
		return "image/jpeg"
	case "png":
		return "image/png"
	case "gif":
		return "image/gif"
	case "webp":
		return "image/webp"
	case "ogg":
		return "audio/ogg; codecs=opus"
	case "mp4":
		return "video/mp4"
	case "avi":
		return "video/avi"
	case "mov":
		return "video/quicktime"
	case "pdf":
		return "application/pdf"
	default:
		return "application/octet-stream"
	}
}

// Function to send a WhatsApp message
// The JID to name as the author of a message being quoted. WhatsApp wants
// the sender of the quoted message here, and the local mirror keeps only the
// bare user part of it, so the server has to be put back: our own JID when we
// sent it, the other party's when it is a 1:1 chat, and the participant's in
// a group -- where a sender already carrying a server (a @lid participant) is
// taken as it stands.
func quoteParticipant(client *whatsmeow.Client, chatJID types.JID, sender string, isFromMe bool) string {
	if isFromMe && client.Store.ID != nil {
		return client.Store.ID.ToNonAD().String()
	}
	if chatJID.Server != types.GroupServer {
		return chatJID.ToNonAD().String()
	}
	if strings.Contains(sender, "@") {
		return sender
	}
	return types.NewJID(sender, types.DefaultUserServer).String()
}

// Build the ContextInfo that makes an outgoing message render as a reply to
// an earlier one -- the quoted bubble above the text, tappable to jump to the
// original. A stanza ID on its own is not enough: receiving clients draw the
// bubble out of QuotedMessage and attribute it with Participant, so a context
// carrying neither arrives as an ordinary message with no visible quote,
// which is exactly what /api/send did before this existed.
//
// The quoted text comes from our own mirror of the chat, so quoting a message
// the bridge never stored is not possible; the caller sends it unquoted
// rather than putting an empty bubble above it.
func buildQuoteContext(client *whatsmeow.Client, store *MessageStore, chatJID types.JID, messageID string, logger waLog.Logger) *waE2E.ContextInfo {
	sender, content, mediaType, _, isFromMe, found, err := store.GetMessageForQuote(messageID, chatJID.String())
	if err != nil {
		logger.Warnf("Could not read message %s in %s to quote it: %v", messageID, chatJID, err)
		return nil
	}
	if !found {
		logger.Warnf("Not quoting %s in %s: no such message in the local store", messageID, chatJID)
		return nil
	}
	// A quote preview is always text here, even when the original was a
	// photo or a voice note: rebuilding the media message without its
	// upload pointers would render as a broken thumbnail, while the
	// caption (or a bare type name) reads correctly.
	text := content
	if text == "" {
		text = "[" + mediaType + "]"
	}
	return &waE2E.ContextInfo{
		StanzaID:      proto.String(messageID),
		Participant:   proto.String(quoteParticipant(client, chatJID, sender, isFromMe)),
		QuotedMessage: &waE2E.Message{Conversation: proto.String(text)},
	}
}

// Hang a quote on a message that is already built, whatever kind it is. Plain
// text is the one that has to change shape: Conversation has nowhere to carry
// a ContextInfo, so a quoted text message goes as an ExtendedTextMessage.
func attachQuote(msg *waE2E.Message, quote *waE2E.ContextInfo, text string) {
	if quote == nil {
		return
	}
	switch {
	case msg.ImageMessage != nil:
		msg.ImageMessage.ContextInfo = quote
	case msg.VideoMessage != nil:
		msg.VideoMessage.ContextInfo = quote
	case msg.AudioMessage != nil:
		msg.AudioMessage.ContextInfo = quote
	case msg.DocumentMessage != nil:
		msg.DocumentMessage.ContextInfo = quote
	default:
		msg.Conversation = nil
		msg.ExtendedTextMessage = &waE2E.ExtendedTextMessage{
			Text:        proto.String(text),
			ContextInfo: quote,
		}
	}
}

func sendWhatsAppMessage(client *whatsmeow.Client, store *MessageStore, recipient string, message string, mediaPath string, gifPlayback bool, replyToMessageID string, logger waLog.Logger) (bool, string, string, *sentMedia) {
	if !client.IsConnected() {
		return false, "Not connected to WhatsApp", "", nil
	}

	// Create JID for recipient
	var recipientJID types.JID
	var err error

	// Check if recipient is a JID
	isJID := strings.Contains(recipient, "@")

	if isJID {
		// Parse the JID string
		recipientJID, err = types.ParseJID(recipient)
		if err != nil {
			return false, fmt.Sprintf("Error parsing JID: %v", err), "", nil
		}
	} else {
		// Create JID from phone number
		recipientJID = types.JID{
			User:   recipient,
			Server: "s.whatsapp.net", // For personal chats
		}
	}

	msg := &waProto.Message{}
	var uploaded *sentMedia

	// Check if we have media to send
	if mediaPath != "" {
		// Read media file
		mediaData, err := os.ReadFile(mediaPath)
		if err != nil {
			return false, fmt.Sprintf("Error reading media file: %v", err), "", nil
		}

		// Determine media type and mime type based on file extension
		fileExt := strings.ToLower(mediaPath[strings.LastIndex(mediaPath, ".")+1:])
		var mediaType whatsmeow.MediaType
		var mimeType string

		// Handle different media types
		switch fileExt {
		// Image types
		case "jpg", "jpeg":
			mediaType = whatsmeow.MediaImage
			mimeType = "image/jpeg"
		case "png":
			mediaType = whatsmeow.MediaImage
			mimeType = "image/png"
		case "gif":
			mediaType = whatsmeow.MediaImage
			mimeType = "image/gif"
		case "webp":
			mediaType = whatsmeow.MediaImage
			mimeType = "image/webp"

		// Audio types
		case "ogg":
			mediaType = whatsmeow.MediaAudio
			mimeType = "audio/ogg; codecs=opus"

		// Video types
		case "mp4":
			mediaType = whatsmeow.MediaVideo
			mimeType = "video/mp4"
		case "avi":
			mediaType = whatsmeow.MediaVideo
			mimeType = "video/avi"
		case "mov":
			mediaType = whatsmeow.MediaVideo
			mimeType = "video/quicktime"

		// Document types
		case "pdf":
			mediaType = whatsmeow.MediaDocument
			mimeType = "application/pdf"

		// Anything else still goes as a document, just untyped
		default:
			mediaType = whatsmeow.MediaDocument
			mimeType = "application/octet-stream"
		}

		// Upload media to WhatsApp servers
		resp, err := client.Upload(context.Background(), mediaData, mediaType)
		if err != nil {
			return false, fmt.Sprintf("Error uploading media: %v", err), "", nil
		}

		fmt.Println("Media uploaded", resp)

		uploaded = &sentMedia{
			URL:           resp.URL,
			DirectPath:    resp.DirectPath,
			MediaKey:      resp.MediaKey,
			FileSHA256:    resp.FileSHA256,
			FileEncSHA256: resp.FileEncSHA256,
			FileLength:    resp.FileLength,
		}

		// Create the appropriate message type based on media type
		switch mediaType {
		case whatsmeow.MediaImage:
			msg.ImageMessage = &waProto.ImageMessage{
				Caption:       proto.String(message),
				Mimetype:      proto.String(mimeType),
				URL:           &resp.URL,
				DirectPath:    &resp.DirectPath,
				MediaKey:      resp.MediaKey,
				FileEncSHA256: resp.FileEncSHA256,
				FileSHA256:    resp.FileSHA256,
				FileLength:    &resp.FileLength,
			}
		case whatsmeow.MediaAudio:
			// Handle ogg audio files
			var seconds uint32 = 30 // Default fallback
			var waveform []byte = nil

			// Try to analyze the ogg file
			if strings.Contains(mimeType, "ogg") {
				analyzedSeconds, analyzedWaveform, err := analyzeOggOpus(mediaData)
				if err == nil {
					seconds = analyzedSeconds
					waveform = analyzedWaveform
				} else {
					return false, fmt.Sprintf("Failed to analyze Ogg Opus file: %v", err), "", nil
				}
			} else {
				fmt.Printf("Not an Ogg Opus file: %s\n", mimeType)
			}

			msg.AudioMessage = &waProto.AudioMessage{
				Mimetype:      proto.String(mimeType),
				URL:           &resp.URL,
				DirectPath:    &resp.DirectPath,
				MediaKey:      resp.MediaKey,
				FileEncSHA256: resp.FileEncSHA256,
				FileSHA256:    resp.FileSHA256,
				FileLength:    &resp.FileLength,
				Seconds:       proto.Uint32(seconds),
				PTT:           proto.Bool(true),
				Waveform:      waveform,
			}
		case whatsmeow.MediaVideo:
			msg.VideoMessage = &waProto.VideoMessage{
				Caption:  proto.String(message),
				Mimetype: proto.String(mimeType),
				// Only ever true when the caller asked: this is what makes
				// the receiving app label the message GIF, start it without
				// a tap and repeat it, so an ordinary video must not get it.
				GifPlayback:   proto.Bool(gifPlayback),
				URL:           &resp.URL,
				DirectPath:    &resp.DirectPath,
				MediaKey:      resp.MediaKey,
				FileEncSHA256: resp.FileEncSHA256,
				FileSHA256:    resp.FileSHA256,
				FileLength:    &resp.FileLength,
			}
		case whatsmeow.MediaDocument:
			msg.DocumentMessage = &waProto.DocumentMessage{
				Title: proto.String(mediaPath[strings.LastIndex(mediaPath, "/")+1:]),
				// Without FileName the phone saves the download with no
				// extension, and Android then finds no app to open it.
				FileName:      proto.String(mediaPath[strings.LastIndex(mediaPath, "/")+1:]),
				Caption:       proto.String(message),
				Mimetype:      proto.String(mimeType),
				URL:           &resp.URL,
				DirectPath:    &resp.DirectPath,
				MediaKey:      resp.MediaKey,
				FileEncSHA256: resp.FileEncSHA256,
				FileSHA256:    resp.FileSHA256,
				FileLength:    &resp.FileLength,
			}
		}
	} else {
		msg.Conversation = proto.String(message)
	}

	// Quote the message this one answers, when the caller named one.
	if replyToMessageID != "" {
		attachQuote(msg, buildQuoteContext(client, store, recipientJID, replyToMessageID, logger), message)
	}

	// The phone app sends a captioned document wrapped in
	// DocumentWithCaptionMessage, and a bare DocumentMessage carrying a
	// caption downloads on Android but won't open. Wrap it the same way,
	// after attachQuote, which looks for msg.DocumentMessage.
	if msg.DocumentMessage != nil && msg.DocumentMessage.GetCaption() != "" {
		msg = &waProto.Message{DocumentWithCaptionMessage: &waProto.FutureProofMessage{
			Message: &waProto.Message{DocumentMessage: msg.DocumentMessage},
		}}
	}

	// Send message
	sendResp, err := client.SendMessage(context.Background(), recipientJID, msg)

	if err != nil {
		return false, fmt.Sprintf("Error sending message: %v", err), "", nil
	}

	return true, fmt.Sprintf("Message sent to %s", recipient), string(sendResp.ID), uploaded
}

// Extract media info from a message. directPath comes straight from
// WhatsApp's own protobuf field (e.g. img.GetDirectPath()) -- it is NOT the
// same as reverse-parsing it out of the URL, which drops the "?ccb=..."
// suffix that WhatsApp's media hosts require and causes downloads to fail
// with 403 regardless of how fresh the message is.
func extractMediaInfo(msg *waProto.Message) (mediaType string, filename string, url string, directPath string, mediaKey []byte, fileSHA256 []byte, fileEncSHA256 []byte, fileLength uint64) {
	if msg == nil {
		return "", "", "", "", nil, nil, nil, 0
	}

	// Check for image message
	if img := msg.GetImageMessage(); img != nil {
		return "image", "image_" + time.Now().Format("20060102_150405") + ".jpg",
			img.GetURL(), img.GetDirectPath(), img.GetMediaKey(), img.GetFileSHA256(), img.GetFileEncSHA256(), img.GetFileLength()
	}

	// Check for video message
	if vid := msg.GetVideoMessage(); vid != nil {
		return "video", "video_" + time.Now().Format("20060102_150405") + ".mp4",
			vid.GetURL(), vid.GetDirectPath(), vid.GetMediaKey(), vid.GetFileSHA256(), vid.GetFileEncSHA256(), vid.GetFileLength()
	}

	// Check for audio message
	if aud := msg.GetAudioMessage(); aud != nil {
		return "audio", "audio_" + time.Now().Format("20060102_150405") + ".ogg",
			aud.GetURL(), aud.GetDirectPath(), aud.GetMediaKey(), aud.GetFileSHA256(), aud.GetFileEncSHA256(), aud.GetFileLength()
	}

	// Check for document message
	if doc := msg.GetDocumentMessage(); doc != nil {
		filename := doc.GetFileName()
		if filename == "" {
			filename = "document_" + time.Now().Format("20060102_150405")
		}
		return "document", filename,
			doc.GetURL(), doc.GetDirectPath(), doc.GetMediaKey(), doc.GetFileSHA256(), doc.GetFileEncSHA256(), doc.GetFileLength()
	}

	return "", "", "", "", nil, nil, nil, 0
}

// Classify a file we are about to send ourselves, mirroring the media_type
// vocabulary extractMediaInfo uses for incoming messages ("image", "video",
// "audio", "document"). Used when recording an outgoing message in the local
// store: the send path picks its WhatsApp media type from the same file
// extension (see sendWhatsAppMessage), so the two stay in step.
func outgoingMediaInfo(mediaPath string) (mediaType string, filename string) {
	if mediaPath == "" {
		return "", ""
	}
	filename = filepath.Base(mediaPath)
	switch strings.ToLower(strings.TrimPrefix(filepath.Ext(mediaPath), ".")) {
	case "jpg", "jpeg", "png", "gif", "webp":
		return "image", filename
	case "mp4", "avi", "mov":
		return "video", filename
	case "ogg":
		return "audio", filename
	default:
		return "document", filename
	}
}

// Extract the ID of the message being replied to (quoted), if any. WhatsApp
// carries this in ContextInfo, which lives on whichever specific message
// type wrapper is actually populated (text, image, video, etc.).
func extractQuotedMessageID(msg *waProto.Message) string {
	if msg == nil {
		return ""
	}
	if extendedText := msg.GetExtendedTextMessage(); extendedText != nil {
		if id := extendedText.GetContextInfo().GetStanzaID(); id != "" {
			return id
		}
	}
	if img := msg.GetImageMessage(); img != nil {
		if id := img.GetContextInfo().GetStanzaID(); id != "" {
			return id
		}
	}
	if vid := msg.GetVideoMessage(); vid != nil {
		if id := vid.GetContextInfo().GetStanzaID(); id != "" {
			return id
		}
	}
	if aud := msg.GetAudioMessage(); aud != nil {
		if id := aud.GetContextInfo().GetStanzaID(); id != "" {
			return id
		}
	}
	if doc := msg.GetDocumentMessage(); doc != nil {
		if id := doc.GetContextInfo().GetStanzaID(); id != "" {
			return id
		}
	}
	return ""
}

// Check whether an incoming message is actually an edit of a previously sent
// message. WhatsApp delivers edits as a new message event wrapping a
// ProtocolMessage of type MESSAGE_EDIT rather than mutating the original
// message in place. The ProtocolMessage's key references the ID of the
// message being edited, and its EditedMessage field carries the corrected
// content. Returns ok=false if msg is not an edit.
func extractEditInfo(msg *waProto.Message) (originalMessageID string, newContent string, ok bool) {
	if msg == nil {
		return "", "", false
	}

	protocolMsg := msg.GetProtocolMessage()
	if protocolMsg == nil || protocolMsg.GetType() != waProto.ProtocolMessage_MESSAGE_EDIT {
		return "", "", false
	}

	originalMessageID = protocolMsg.GetKey().GetID()
	if originalMessageID == "" {
		return "", "", false
	}

	newContent = extractTextContent(protocolMsg.GetEditedMessage())
	return originalMessageID, newContent, true
}

// Check whether an incoming message is actually a "delete for everyone" of a
// previously sent message. Unlike edits, whatsmeow does NOT unwrap this --
// it arrives as an ordinary events.Message whose Message is itself a
// ProtocolMessage of type REVOKE, referencing the deleted message's ID via
// its key. Returns ok=false if msg is not a revoke.
func extractRevokeInfo(msg *waProto.Message) (deletedMessageID string, ok bool) {
	if msg == nil {
		return "", false
	}

	protocolMsg := msg.GetProtocolMessage()
	if protocolMsg == nil || protocolMsg.GetType() != waProto.ProtocolMessage_REVOKE {
		return "", false
	}

	deletedMessageID = protocolMsg.GetKey().GetID()
	if deletedMessageID == "" {
		return "", false
	}

	return deletedMessageID, true
}

// Handle regular incoming messages with media support
func handleMessage(client *whatsmeow.Client, messageStore *MessageStore, webhookManager *WebhookManager, msg *events.Message, logger waLog.Logger) {
	// Save message to database
	chatJID := msg.Info.Chat.String()
	sender := msg.Info.Sender.User

	// Diagnostics: edit/delete detection has been a recurring source of
	// silent no-ops (an edit or revoke that never got logged at all made it
	// impossible to tell "the event didn't arrive" from "the event arrived
	// but detection missed it"). Log one line per live message event with
	// the signals both detectors key off of, before either detector runs.
	logger.Infof("Received message event: id=%s chat=%s isFromMe=%v isEdit=%v", msg.Info.ID, chatJID, msg.Info.IsFromMe, msg.IsEdit)

	// Get appropriate chat name (pass nil for conversation since we don't have one for regular messages)
	name := GetChatName(client, messageStore, msg.Info.Chat, chatJID, nil, sender, logger)

	// Update chat in database with the message timestamp (keeps last message time updated)
	err := messageStore.StoreChat(chatJID, name, msg.Info.Timestamp)
	if err != nil {
		logger.Warnf("Failed to store chat: %v", err)
	}

	// A reaction is not a message of its own: it goes in the reactions table
	// against the message it targets, and the webhook fires so the watchers
	// wake up and look.
	if reaction := msg.Message.GetReactionMessage(); reaction != nil {
		targetID := reaction.GetKey().GetID()
		if err := messageStore.StoreReaction(targetID, chatJID, sender, reaction.GetText(), msg.Info.Timestamp, msg.Info.IsFromMe, false); err != nil {
			logger.Warnf("Failed to store reaction %q by %s on %s: %v", reaction.GetText(), sender, targetID, err)
			return
		}
		logger.Infof("Stored reaction %q by %s on message %s in chat %s", reaction.GetText(), sender, targetID, chatJID)
		if webhookManager != nil {
			webhookManager.Fire(WebhookMessagePayload{
				Event:     "reaction",
				ID:        targetID,
				ChatJID:   chatJID,
				Sender:    sender,
				Content:   reaction.GetText(),
				Timestamp: msg.Info.Timestamp.Format(time.RFC3339),
				IsFromMe:  msg.Info.IsFromMe,
			}, logger)
		}
		return
	}

	if deletedMessageID, isRevoke := extractRevokeInfo(msg.Message); isRevoke {
		logger.Infof("Message %s matched revoke path (deletes %s)", msg.Info.ID, deletedMessageID)
		if err := messageStore.MarkMessageDeleted(deletedMessageID, chatJID, msg.Info.Timestamp); err != nil {
			logger.Warnf("Failed to mark message %s deleted: %v", deletedMessageID, err)
		} else {
			logger.Infof("Marked message %s in chat %s as deleted", deletedMessageID, chatJID)
		}
		return
	}

	// Extract text content
	content := extractTextContent(msg.Message)

	// whatsmeow sets IsEdit directly (events.Message.UnwrapRaw unwraps the
	// top-level EditedMessage/FutureProofMessage wrapper and sets this flag)
	// whenever this event is a live edit notification -- this is a more
	// direct signal than inferring an edit from content differing at an
	// existing ID. It's also safe to key the actual DB update on msg.Info.ID:
	// per whatsmeow's own send path (Client.SendMessage sets req.ID from the
	// edited message's ProtocolMessage.Key when message.EditedMessage != nil,
	// see send.go), WhatsApp reuses the *original* message's stanza ID for
	// edit notifications, so msg.Info.ID here already equals the row to
	// update. The old content is still looked up, but only for logging.
	if msg.IsEdit {
		oldContent, hadOldRow, lookupErr := messageStore.GetMessageContent(msg.Info.ID, chatJID)
		if lookupErr != nil {
			logger.Warnf("IsEdit=true for message %s but failed to look up its previous content: %v", msg.Info.ID, lookupErr)
		}
		if err := messageStore.UpdateMessageContent(msg.Info.ID, chatJID, content, msg.Info.Timestamp); err != nil {
			logger.Warnf("IsEdit=true for message %s but failed to update it: %v", msg.Info.ID, err)
		} else if hadOldRow {
			logger.Infof("Updated message %s in chat %s with edited content: %q -> %q", msg.Info.ID, chatJID, oldContent, content)
		} else {
			logger.Infof("Updated message %s in chat %s with edited content (no prior local row found)", msg.Info.ID, chatJID)
		}
		return
	}

	// Fallback: whatsmeow's IsEdit flag isn't set for every live edit event
	// (observed live: a group-chat edit arrived as a still-wrapped
	// ProtocolMessage that UnwrapRaw didn't catch, leaving IsEdit=false and
	// content empty -- that silently hit "skip, no content" below and the
	// edit was dropped entirely). extractEditInfo already parses this exact
	// raw-wrapper shape correctly for the history-sync path; reuse it here
	// for live events whatsmeow's own flag misses.
	if originalMessageID, newContent, isEdit := extractEditInfo(msg.Message); isEdit {
		oldContent, hadOldRow, lookupErr := messageStore.GetMessageContent(originalMessageID, chatJID)
		if lookupErr != nil {
			logger.Warnf("Raw-wrapper edit for message %s but failed to look up its previous content: %v", originalMessageID, lookupErr)
		}
		if err := messageStore.UpdateMessageContent(originalMessageID, chatJID, newContent, msg.Info.Timestamp); err != nil {
			logger.Warnf("Raw-wrapper edit for message %s but failed to update it: %v", originalMessageID, err)
		} else if hadOldRow {
			logger.Infof("Updated message %s in chat %s with edited content (raw-wrapper fallback): %q -> %q", originalMessageID, chatJID, oldContent, newContent)
		} else {
			logger.Infof("Updated message %s in chat %s with edited content (raw-wrapper fallback, no prior local row found)", originalMessageID, chatJID)
		}
		return
	}

	// Third fallback: WhatsApp's newer "message secret" encryption scheme
	// (also used for reactions and poll votes) wraps some edits in a
	// SecretEncryptedMessage with SecretEncType=MESSAGE_EDIT, rather than
	// either shape the two detectors above handle -- confirmed via
	// diagnostic logging on a live edit that both missed: msg.IsEdit was
	// false, extractEditInfo found no plain ProtocolMessage wrapper, but the
	// raw proto was secretEncryptedMessage{...secretEncType:MESSAGE_EDIT}
	// with the real content AES-encrypted inside encPayload. whatsmeow ships
	// a decryptor for exactly this shape (used elsewhere for reactions/poll
	// votes); it just wasn't wired into live edit handling until now.
	if encMsg := msg.Message.GetSecretEncryptedMessage(); encMsg != nil && encMsg.GetSecretEncType() == waE2E.SecretEncryptedMessage_MESSAGE_EDIT {
		originalMessageID := encMsg.GetTargetMessageKey().GetID()
		decrypted, err := client.DecryptSecretEncryptedMessage(context.Background(), msg)
		if err != nil {
			logger.Warnf("Failed to decrypt secret-encrypted edit for message %s (target %s): %v", msg.Info.ID, originalMessageID, err)
			return
		}
		// The decrypted message isn't the final text message directly -- it
		// wraps it one level deeper as EditedMessage (a FutureProofMessage)
		// containing the real Message. The msg.IsEdit=true path above gets
		// this unwrapping for free from whatsmeow's own UnwrapRaw; manual
		// decryption here bypasses that, so unwrap it explicitly. (Confirmed
		// live: without this, extractTextContent(decrypted) came back "".)
		// Diagnostic dump (from the previous deploy) showed the decrypted
		// message is itself a ProtocolMessage{type:MESSAGE_EDIT,
		// editedMessage:{conversation:"..."}} -- exactly the shape
		// extractEditInfo already parses (it's the same wrapper the plain,
		// non-encrypted edit fallback above handles), not a FutureProofMessage
		// as guessed before. Reuse it directly instead of re-deriving.
		newContent := extractTextContent(decrypted)
		if newContent == "" {
			if _, editedContent, isEdit := extractEditInfo(decrypted); isEdit {
				newContent = editedContent
			}
		}
		if newContent == "" {
			logger.Infof("Secret-encrypted edit for %s decrypted but content still empty -- raw decrypted proto: %s", originalMessageID, decrypted.String())
		}
		oldContent, hadOldRow, lookupErr := messageStore.GetMessageContent(originalMessageID, chatJID)
		if lookupErr != nil {
			logger.Warnf("Secret-encrypted edit for message %s but failed to look up its previous content: %v", originalMessageID, lookupErr)
		}
		if err := messageStore.UpdateMessageContent(originalMessageID, chatJID, newContent, msg.Info.Timestamp); err != nil {
			logger.Warnf("Secret-encrypted edit for message %s but failed to update it: %v", originalMessageID, err)
		} else if hadOldRow {
			logger.Infof("Updated message %s in chat %s with edited content (secret-encrypted fallback): %q -> %q", originalMessageID, chatJID, oldContent, newContent)
		} else {
			logger.Infof("Updated message %s in chat %s with edited content (secret-encrypted fallback, no prior local row found)", originalMessageID, chatJID)
		}
		return
	}

	// Extract media info
	mediaType, filename, url, directPath, mediaKey, fileSHA256, fileEncSHA256, fileLength := extractMediaInfo(msg.Message)

	// Extract quoted (replied-to) message ID, if any
	quotedMessageID := extractQuotedMessageID(msg.Message)

	// Skip if there's no content and no media
	if content == "" && mediaType == "" {
		// Diagnostic: this is the exact dead-end edit detection has hit
		// twice now (msg.IsEdit=false AND extractEditInfo doesn't recognize
		// the wrapper shape either, for reasons unknown -- both prior fixes
		// were guesses based on log lines that don't show the actual
		// message structure). Dump it in full so the next occurrence is
		// diagnosable instead of another guess.
		logger.Infof("Skipping message %s (no content, no media) -- raw proto: %s", msg.Info.ID, msg.Message.String())
		return
	}

	// Store message in database
	err = messageStore.StoreMessage(
		msg.Info.ID,
		chatJID,
		sender,
		content,
		msg.Info.Timestamp,
		msg.Info.IsFromMe,
		mediaType,
		filename,
		url,
		directPath,
		mediaKey,
		fileSHA256,
		fileEncSHA256,
		fileLength,
		quotedMessageID,
	)

	if err != nil {
		logger.Warnf("Failed to store message: %v", err)
	} else {
		// Log message reception
		timestamp := msg.Info.Timestamp.Format("2006-01-02 15:04:05")
		direction := "←"
		if msg.Info.IsFromMe {
			direction = "→"
		}

		// Log based on message type
		if mediaType != "" {
			fmt.Printf("[%s] %s %s: [%s: %s] %s\n", timestamp, direction, sender, mediaType, filename, content)
		} else if content != "" {
			fmt.Printf("[%s] %s %s: %s\n", timestamp, direction, sender, content)
		}

		if webhookManager != nil {
			webhookManager.Fire(WebhookMessagePayload{
				Event:     "message",
				ID:        msg.Info.ID,
				ChatJID:   chatJID,
				Sender:    sender,
				Content:   content,
				Timestamp: msg.Info.Timestamp.Format(time.RFC3339),
				IsFromMe:  msg.Info.IsFromMe,
				MediaType: mediaType,
				Filename:  filename,
			}, logger)
		}

		// Proactively download media right away rather than waiting for an
		// on-demand /api/download request -- WhatsApp's media hosts have
		// been observed rejecting fetches for messages that are only
		// minutes old, so waiting is not reliable. Runs in the background
		// so it never blocks live message processing.
		if mediaType != "" {
			go func(msgID string) {
				success, _, _, path, err := downloadMedia(client, messageStore, msgID, chatJID)
				if err != nil {
					logger.Warnf("Proactive media download failed for message %s: %v", msgID, err)
				} else if success {
					logger.Infof("Proactively downloaded media for message %s to %s", msgID, path)
				}
			}(msg.Info.ID)
		}
	}
}

// DownloadMediaRequest represents the request body for the download media API
type DownloadMediaRequest struct {
	MessageID string `json:"message_id"`
	ChatJID   string `json:"chat_jid"`
}

// DownloadMediaResponse represents the response for the download media API
type DownloadMediaResponse struct {
	Success  bool   `json:"success"`
	Message  string `json:"message"`
	Filename string `json:"filename,omitempty"`
	Path     string `json:"path,omitempty"`
}

// WebhookRequest represents the request body for registering/unregistering a webhook
type WebhookRequest struct {
	URL string `json:"url"`
}

// WebhookResponse is returned by the webhook management endpoints
type WebhookResponse struct {
	Success  bool     `json:"success"`
	Message  string   `json:"message"`
	Webhooks []string `json:"webhooks,omitempty"`
}

// WebhookMessagePayload is POSTed to every registered webhook when a new message arrives
type WebhookMessagePayload struct {
	Event     string `json:"event"`
	ID        string `json:"id"`
	ChatJID   string `json:"chat_jid"`
	Sender    string `json:"sender"`
	Content   string `json:"content"`
	Timestamp string `json:"timestamp"`
	IsFromMe  bool   `json:"is_from_me"`
	MediaType string `json:"media_type,omitempty"`
	Filename  string `json:"filename,omitempty"`
}

// WebhookManager tracks registered webhook URLs and fires them on new messages.
// Registrations persist to a JSON file so they survive a bridge restart.
type WebhookManager struct {
	mu       sync.Mutex
	path     string
	webhooks []string
}

func NewWebhookManager(path string) *WebhookManager {
	wm := &WebhookManager{path: path}
	if data, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(data, &wm.webhooks)
	}
	return wm
}

func (wm *WebhookManager) save() error {
	data, err := json.Marshal(wm.webhooks)
	if err != nil {
		return err
	}
	return os.WriteFile(wm.path, data, 0644)
}

func (wm *WebhookManager) Register(url string) error {
	wm.mu.Lock()
	defer wm.mu.Unlock()
	for _, existing := range wm.webhooks {
		if existing == url {
			return nil
		}
	}
	wm.webhooks = append(wm.webhooks, url)
	return wm.save()
}

func (wm *WebhookManager) Unregister(url string) (bool, error) {
	wm.mu.Lock()
	defer wm.mu.Unlock()
	for i, existing := range wm.webhooks {
		if existing == url {
			wm.webhooks = append(wm.webhooks[:i], wm.webhooks[i+1:]...)
			return true, wm.save()
		}
	}
	return false, nil
}

func (wm *WebhookManager) List() []string {
	wm.mu.Lock()
	defer wm.mu.Unlock()
	out := make([]string, len(wm.webhooks))
	copy(out, wm.webhooks)
	return out
}

// Fire POSTs the payload to every registered webhook URL concurrently, with a
// short timeout each. Failures are logged but never block message processing.
func (wm *WebhookManager) Fire(payload WebhookMessagePayload, logger waLog.Logger) {
	urls := wm.List()
	if len(urls) == 0 {
		return
	}
	body, err := json.Marshal(payload)
	if err != nil {
		logger.Warnf("Failed to marshal webhook payload: %v", err)
		return
	}
	client := &http.Client{Timeout: 5 * time.Second}
	for _, url := range urls {
		go func(url string) {
			resp, err := client.Post(url, "application/json", bytes.NewReader(body))
			if err != nil {
				logger.Warnf("Webhook POST to %s failed: %v", url, err)
				return
			}
			resp.Body.Close()
		}(url)
	}
}

// Store additional media info in the database
func (store *MessageStore) StoreMediaInfo(id, chatJID, url string, mediaKey, fileSHA256, fileEncSHA256 []byte, fileLength uint64) error {
	_, err := store.db.Exec(
		"UPDATE messages SET url = ?, media_key = ?, file_sha256 = ?, file_enc_sha256 = ?, file_length = ? WHERE id = ? AND chat_jid = ?",
		url, mediaKey, fileSHA256, fileEncSHA256, fileLength, id, chatJID,
	)
	return err
}

// Get media info from the database
func (store *MessageStore) GetMediaInfo(id, chatJID string) (string, string, string, string, []byte, []byte, []byte, uint64, error) {
	var mediaType, filename, url string
	var directPath sql.NullString
	var mediaKey, fileSHA256, fileEncSHA256 []byte
	var fileLength uint64

	err := store.db.QueryRow(
		"SELECT media_type, filename, url, direct_path, media_key, file_sha256, file_enc_sha256, file_length FROM messages WHERE id = ? AND chat_jid = ?",
		id, chatJID,
	).Scan(&mediaType, &filename, &url, &directPath, &mediaKey, &fileSHA256, &fileEncSHA256, &fileLength)

	return mediaType, filename, url, directPath.String, mediaKey, fileSHA256, fileEncSHA256, fileLength, err
}

// MediaDownloader implements the whatsmeow.DownloadableMessage interface
type MediaDownloader struct {
	URL           string
	DirectPath    string
	MediaKey      []byte
	FileLength    uint64
	FileSHA256    []byte
	FileEncSHA256 []byte
	MediaType     whatsmeow.MediaType
}

// GetDirectPath implements the DownloadableMessage interface
func (d *MediaDownloader) GetDirectPath() string {
	return d.DirectPath
}

// GetURL implements the DownloadableMessage interface
func (d *MediaDownloader) GetURL() string {
	return d.URL
}

// GetMediaKey implements the DownloadableMessage interface
func (d *MediaDownloader) GetMediaKey() []byte {
	return d.MediaKey
}

// GetFileLength implements the DownloadableMessage interface
func (d *MediaDownloader) GetFileLength() uint64 {
	return d.FileLength
}

// GetFileSHA256 implements the DownloadableMessage interface
func (d *MediaDownloader) GetFileSHA256() []byte {
	return d.FileSHA256
}

// GetFileEncSHA256 implements the DownloadableMessage interface
func (d *MediaDownloader) GetFileEncSHA256() []byte {
	return d.FileEncSHA256
}

// GetMediaType implements the DownloadableMessage interface
func (d *MediaDownloader) GetMediaType() whatsmeow.MediaType {
	return d.MediaType
}

// Function to download media from a message
func downloadMedia(client *whatsmeow.Client, messageStore *MessageStore, messageID, chatJID string) (bool, string, string, string, error) {
	// Query the database for the message
	var mediaType, filename, url, storedDirectPath string
	var mediaKey, fileSHA256, fileEncSHA256 []byte
	var fileLength uint64
	var err error

	// First, check if we already have this file
	chatDir := fmt.Sprintf("store/%s", strings.ReplaceAll(chatJID, ":", "_"))
	localPath := ""

	// Get media info from the database
	mediaType, filename, url, storedDirectPath, mediaKey, fileSHA256, fileEncSHA256, fileLength, err = messageStore.GetMediaInfo(messageID, chatJID)

	if err != nil {
		// Try to get basic info if extended info isn't available
		err = messageStore.db.QueryRow(
			"SELECT media_type, filename FROM messages WHERE id = ? AND chat_jid = ?",
			messageID, chatJID,
		).Scan(&mediaType, &filename)

		if err != nil {
			return false, "", "", "", fmt.Errorf("failed to find message: %v", err)
		}
	}

	// Check if this is a media message
	if mediaType == "" {
		return false, "", "", "", fmt.Errorf("not a media message")
	}

	// Create directory for the chat if it doesn't exist
	if err := os.MkdirAll(chatDir, 0755); err != nil {
		return false, "", "", "", fmt.Errorf("failed to create chat directory: %v", err)
	}

	// Generate a local path for the file. Names come from the receive
	// time to the second (or the sender's document name), so two photos sent
	// together share one; give each such message its own file, suffixed with
	// its id, or the second download silently returns the first one's bytes.
	localName := filename
	var sameName int
	if err := messageStore.db.QueryRow(
		"SELECT COUNT(*) FROM messages WHERE chat_jid = ? AND filename = ? AND id != ?",
		chatJID, filename, messageID,
	).Scan(&sameName); err == nil && sameName > 0 {
		ext := filepath.Ext(filename)
		localName = strings.TrimSuffix(filename, ext) + "_" + messageID + ext
	}
	localPath = fmt.Sprintf("%s/%s", chatDir, localName)

	// Get absolute path
	absPath, err := filepath.Abs(localPath)
	if err != nil {
		return false, "", "", "", fmt.Errorf("failed to get absolute path: %v", err)
	}

	// Check if file already exists
	if _, err := os.Stat(localPath); err == nil {
		// File exists, return it
		return true, mediaType, localName, absPath, nil
	}

	// If we don't have all the media info we need, we can't download
	if url == "" || len(mediaKey) == 0 || len(fileSHA256) == 0 || len(fileEncSHA256) == 0 || fileLength == 0 {
		return false, "", "", "", fmt.Errorf("incomplete media information for download")
	}

	fmt.Printf("Attempting to download media for message %s in chat %s...\n", messageID, chatJID)

	// Prefer the real direct_path captured straight from WhatsApp's protobuf
	// message at receive time. Fall back to reconstructing it from the
	// stored URL for older rows that predate that column.
	directPath := storedDirectPath
	if directPath == "" {
		directPath = extractDirectPathFromURL(url)
	}

	// Create a downloader that implements DownloadableMessage
	var waMediaType whatsmeow.MediaType
	switch mediaType {
	case "image":
		waMediaType = whatsmeow.MediaImage
	case "video":
		waMediaType = whatsmeow.MediaVideo
	case "audio":
		waMediaType = whatsmeow.MediaAudio
	case "document":
		waMediaType = whatsmeow.MediaDocument
	default:
		return false, "", "", "", fmt.Errorf("unsupported media type: %s", mediaType)
	}

	downloader := &MediaDownloader{
		URL:           url,
		DirectPath:    directPath,
		MediaKey:      mediaKey,
		FileLength:    fileLength,
		FileSHA256:    fileSHA256,
		FileEncSHA256: fileEncSHA256,
		MediaType:     waMediaType,
	}

	// Download the media using whatsmeow client
	mediaData, err := client.Download(context.Background(), downloader)
	if err != nil {
		return false, "", "", "", fmt.Errorf("failed to download media: %v", err)
	}

	// Save the downloaded media to file
	if err := os.WriteFile(localPath, mediaData, 0644); err != nil {
		return false, "", "", "", fmt.Errorf("failed to save media file: %v", err)
	}

	fmt.Printf("Successfully downloaded %s media to %s (%d bytes)\n", mediaType, absPath, len(mediaData))
	return true, mediaType, localName, absPath, nil
}

// Extract direct path from a WhatsApp media URL
// extractDirectPathFromURL is a fallback for rows stored before the
// direct_path column existed (new messages get the real value straight from
// WhatsApp's protobuf via extractMediaInfo instead). WhatsApp's actual
// direct_path includes the "?ccb=..." query parameter -- whatsmeow appends
// "&hash=...&mms-type=..." directly onto it when building the download URL,
// so dropping the "?ccb=..." here (as this used to do) produces a malformed
// URL with no "?" at all, which the media host rejects with 403 regardless
// of how fresh the message is.
func extractDirectPathFromURL(url string) string {
	// Example URL: https://mmg.whatsapp.net/v/t62.7118-24/13812002_..._n.enc?ccb=11-4&oh=...

	parts := strings.SplitN(url, ".net/", 2)
	if len(parts) < 2 {
		return url // Return original URL if parsing fails
	}

	pathPart := parts[1]
	pathAndQuery := strings.SplitN(pathPart, "?", 2)
	path := pathAndQuery[0]
	if len(pathAndQuery) < 2 {
		return "/" + path
	}

	// Keep only the ccb param -- oh/oe/_nc_sid/mms3 are signed-URL artifacts,
	// not part of the canonical direct_path.
	for _, kv := range strings.Split(pathAndQuery[1], "&") {
		if strings.HasPrefix(kv, "ccb=") {
			return "/" + path + "?" + kv
		}
	}
	return "/" + path
}

// Start a REST API server to expose the WhatsApp client functionality
func startRESTServer(client *whatsmeow.Client, messageStore *MessageStore, webhookManager *WebhookManager, port int, logger waLog.Logger) {
	// Handler for sending messages
	http.HandleFunc("/api/send", func(w http.ResponseWriter, r *http.Request) {
		// Only allow POST requests
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		// Parse the request body
		var req SendMessageRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}

		// Validate request
		if req.Recipient == "" {
			http.Error(w, "Recipient is required", http.StatusBadRequest)
			return
		}

		if req.Message == "" && req.MediaPath == "" {
			http.Error(w, "Message or media path is required", http.StatusBadRequest)
			return
		}

		fmt.Println("Received request to send message", req.Message, req.MediaPath)

		// Send the message
		success, message, messageID, uploaded := sendWhatsAppMessage(client, messageStore, req.Recipient, req.Message, req.MediaPath, req.GifPlayback, req.ReplyToMessageID, logger)
		fmt.Println("Message sent", success, message, messageID)

		// Record what we just sent in the local message store. WhatsApp does
		// not echo our own sends back to us as events.Message, so without
		// this the local mirror of a chat holds only the incoming half of the
		// conversation -- every question, none of the answers -- and anything
		// reading messages.db later (search, an export, a watcher building
		// history) sees a monologue.
		//
		// This does NOT reopen the feedback loop that kept AI replies out of
		// the store in the first place: a watcher finds work by polling this
		// same table, so a reply landing in it would be read back as if the
		// user had typed it. What keeps that from happening is the tag every
		// watcher prefixes its replies with ("[claude] " for the direct
		// session, "[ai] " for the friend watcher, plus a lane's own tag) --
		// each one already skips rows whose content starts with its prefix,
		// so a stored reply is seen and discarded rather than answered. The
		// tag is load-bearing for that reason: in a self-chat is_from_me is 1
		// on questions and answers alike and cannot tell them apart.
		//
		// Best-effort, like the reply link below: the send already succeeded
		// on the WhatsApp side, so a store failure must not fail the request.
		if success && messageID != "" {
			mediaType, filename := outgoingMediaInfo(req.MediaPath)
			// Keep what the upload returned, not just the file's name: a
			// caption edit (/api/edit below) rebuilds the same media message
			// out of these pointers, and a row without them can only be
			// replaced by plain text -- which would quietly drop the file
			// out of the chat along with the wrong caption.
			var mediaURL, directPath string
			var mediaKey, fileSHA256, fileEncSHA256 []byte
			var fileLength uint64
			if uploaded != nil {
				mediaURL, directPath = uploaded.URL, uploaded.DirectPath
				mediaKey, fileSHA256 = uploaded.MediaKey, uploaded.FileSHA256
				fileEncSHA256, fileLength = uploaded.FileEncSHA256, uploaded.FileLength
			}
			// Timestamp in UTC to match the format handleMessage stores for
			// incoming messages -- watchers compare these as strings, so a
			// local-zone offset here would sort wrong against the rest.
			if err := messageStore.StoreMessage(
				messageID, req.Recipient, client.Store.ID.User, req.Message,
				time.Now().UTC(), true, mediaType, filename,
				mediaURL, directPath, mediaKey, fileSHA256, fileEncSHA256, fileLength, req.ReplyToMessageID,
			); err != nil {
				logger.Warnf("Failed to store outgoing message %s in chat %s: %v", messageID, req.Recipient, err)
			}
		}

		// If the caller told us which question this message answers, record
		// the link so a watcher can later revoke this reply if the question
		// gets deleted. Best-effort: a failure here shouldn't fail the send,
		// which already succeeded on the WhatsApp side.
		if success && req.ReplyToMessageID != "" && messageID != "" {
			if err := messageStore.RecordAIReplyLink(messageID, req.ReplyToMessageID, req.Recipient, time.Now()); err != nil {
				logger.Warnf("Failed to record AI reply link (reply=%s question=%s chat=%s): %v", messageID, req.ReplyToMessageID, req.Recipient, err)
			} else {
				logger.Infof("Recorded AI reply link: reply=%s answers question=%s in chat=%s", messageID, req.ReplyToMessageID, req.Recipient)
			}
		}

		// Set response headers
		w.Header().Set("Content-Type", "application/json")

		// Set appropriate status code
		if !success {
			w.WriteHeader(http.StatusInternalServerError)
		}

		// Send response
		json.NewEncoder(w).Encode(SendMessageResponse{
			Success:   success,
			Message:   message,
			MessageID: messageID,
		})
	})

	// Handler for revoking (deleting for everyone) a previously sent message.
	// Mirrors the /api/send handler's style. Used by watchers to delete their
	// own AI-generated reply when the question it answered gets deleted.
	http.HandleFunc("/api/revoke", func(w http.ResponseWriter, r *http.Request) {
		// Only allow POST requests
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		// Parse the request body
		var req RevokeMessageRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}

		// Validate request
		if req.Recipient == "" || req.MessageID == "" {
			http.Error(w, "Recipient and message_id are required", http.StatusBadRequest)
			return
		}

		fmt.Println("Received request to revoke message", req.MessageID, "in", req.Recipient)

		w.Header().Set("Content-Type", "application/json")

		if !client.IsConnected() {
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: "Not connected to WhatsApp"})
			return
		}

		chatJID, err := types.ParseJID(req.Recipient)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: fmt.Sprintf("Error parsing JID: %v", err)})
			return
		}

		_, err = client.RevokeMessage(context.Background(), chatJID, types.MessageID(req.MessageID))
		if err != nil {
			logger.Warnf("Failed to revoke message %s in chat %s: %v", req.MessageID, req.Recipient, err)
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: fmt.Sprintf("Error revoking message: %v", err)})
			return
		}

		// Same reasoning as the edit handler above: outgoing messages are
		// recorded at send time, so a revoked one needs its row marked
		// deleted or the store keeps showing a message the chat no longer
		// has. Best-effort -- and a no-op error for anything sent before
		// outgoing messages were recorded, which has no row to mark.
		if err := messageStore.MarkMessageDeleted(req.MessageID, req.Recipient, time.Now().UTC()); err != nil {
			logger.Warnf("Revoked message %s in chat %s but failed to mark the stored copy deleted: %v", req.MessageID, req.Recipient, err)
		}

		logger.Infof("Revoked message %s in chat %s", req.MessageID, req.Recipient)
		json.NewEncoder(w).Encode(RevokeMessageResponse{Success: true, Message: fmt.Sprintf("Revoked message %s", req.MessageID)})
	})

	// Handler for reacting to a message. The target's author has to be named
	// in the reaction's key, so it is looked up in the local mirror: our own
	// messages go with an empty sender (whatsmeow's key for FromMe), a 1:1
	// chat's with the other party, and a group's with the participant -- as
	// a @lid JID when the LID store knows the stored user part as one.
	http.HandleFunc("/api/react", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var req ReactRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}
		if req.Recipient == "" || req.MessageID == "" {
			http.Error(w, "Recipient and message_id are required", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if !client.IsConnected() {
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: "Not connected to WhatsApp"})
			return
		}
		chatJID, err := types.ParseJID(req.Recipient)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: fmt.Sprintf("Error parsing JID: %v", err)})
			return
		}
		sender, _, _, _, isFromMe, found, err := messageStore.GetMessageForQuote(req.MessageID, req.Recipient)
		if err != nil {
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: fmt.Sprintf("Error reading message: %v", err)})
			return
		}
		if !found && chatJID.Server == types.GroupServer {
			w.WriteHeader(http.StatusNotFound)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: "No such message in the local store, so its author is unknown"})
			return
		}
		targetSender := types.EmptyJID
		switch {
		case found && isFromMe:
		case chatJID.Server != types.GroupServer:
			targetSender = chatJID.ToNonAD()
		case strings.Contains(sender, "@"):
			targetSender, _ = types.ParseJID(sender)
		default:
			targetSender = types.NewJID(sender, types.DefaultUserServer)
			lid := types.NewJID(sender, types.HiddenUserServer)
			if pn, err := client.Store.LIDs.GetPNForLID(context.Background(), lid); err == nil && !pn.IsEmpty() {
				targetSender = lid
			}
		}
		if _, err := client.SendMessage(context.Background(), chatJID, client.BuildReaction(chatJID, targetSender, types.MessageID(req.MessageID), req.Emoji)); err != nil {
			logger.Warnf("Failed to react %q to %s in %s: %v", req.Emoji, req.MessageID, req.Recipient, err)
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(RevokeMessageResponse{Success: false, Message: fmt.Sprintf("Error sending reaction: %v", err)})
			return
		}
		ownUser := ""
		if client.Store.ID != nil {
			ownUser = client.Store.ID.User
		}
		if err := messageStore.StoreReaction(req.MessageID, req.Recipient, ownUser, req.Emoji, time.Now().UTC(), true, true); err != nil {
			logger.Warnf("Reacted to %s in %s but failed to record it: %v", req.MessageID, req.Recipient, err)
		}
		logger.Infof("Reacted %q to message %s in chat %s", req.Emoji, req.MessageID, req.Recipient)
		json.NewEncoder(w).Encode(RevokeMessageResponse{Success: true, Message: fmt.Sprintf("Reacted %q to %s", req.Emoji, req.MessageID)})
	})

	// Handler for editing a previously sent message in place. Mirrors
	// /api/revoke's style. Used by watchers to update their own AI reply's
	// text when the question it answered gets edited into something that
	// changes the answer, instead of posting a second, separate reply.
	http.HandleFunc("/api/edit", func(w http.ResponseWriter, r *http.Request) {
		// Only allow POST requests
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		// Parse the request body
		var req EditMessageRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}

		// Validate request
		if req.Recipient == "" || req.MessageID == "" || req.Message == "" {
			http.Error(w, "Recipient, message_id, and message are required", http.StatusBadRequest)
			return
		}

		fmt.Println("Received request to edit message", req.MessageID, "in", req.Recipient)

		w.Header().Set("Content-Type", "application/json")

		if !client.IsConnected() {
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(EditMessageResponse{Success: false, Message: "Not connected to WhatsApp"})
			return
		}

		chatJID, err := types.ParseJID(req.Recipient)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(EditMessageResponse{Success: false, Message: fmt.Sprintf("Error parsing JID: %v", err)})
			return
		}

		// What goes in the message's place. An edit replaces the message
		// whole, so a bare Conversation sent in place of a document takes
		// the file out of the chat along with the wrong caption. A media
		// message's caption is the only part of it an edit can reach: build
		// the same message again from the pointers stored at send time and
		// put the new text in its caption.
		body := &waE2E.Message{Conversation: proto.String(req.Message)}
		mediaType, filename, mediaURL, directPath, mediaKey, fileSHA256, fileEncSHA256, fileLength, err :=
			messageStore.GetMediaInfo(req.MessageID, req.Recipient)
		if err != nil && err != sql.ErrNoRows {
			logger.Warnf("Could not read media info for %s in %s: %v", req.MessageID, req.Recipient, err)
		}
		if err == nil && mediaType != "" {
			if directPath == "" {
				directPath = extractDirectPathFromURL(mediaURL)
			}
			if mediaURL == "" || len(mediaKey) == 0 {
				// Either an incoming message, or one sent before the send
				// path started keeping its upload pointers. The file cannot
				// be put back, and editing it as text would delete it from
				// the chat, so refuse and let the caller correct in a
				// message of its own.
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(EditMessageResponse{Success: false, Message: fmt.Sprintf(
					"the stored copy of %s keeps no upload pointers, so its caption cannot be edited "+
						"without dropping the attachment", req.MessageID)})
				return
			}
			mimetype := mimeForFilename(filename)
			switch mediaType {
			case "image":
				body = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{
					Caption:       proto.String(req.Message),
					Mimetype:      proto.String(mimetype),
					URL:           &mediaURL,
					DirectPath:    &directPath,
					MediaKey:      mediaKey,
					FileEncSHA256: fileEncSHA256,
					FileSHA256:    fileSHA256,
					FileLength:    &fileLength,
				}}
			case "video":
				body = &waE2E.Message{VideoMessage: &waE2E.VideoMessage{
					Caption:       proto.String(req.Message),
					Mimetype:      proto.String(mimetype),
					URL:           &mediaURL,
					DirectPath:    &directPath,
					MediaKey:      mediaKey,
					FileEncSHA256: fileEncSHA256,
					FileSHA256:    fileSHA256,
					FileLength:    &fileLength,
				}}
			case "document":
				body = &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{
					Title:         proto.String(filename),
					FileName:      proto.String(filename),
					Caption:       proto.String(req.Message),
					Mimetype:      proto.String(mimetype),
					URL:           &mediaURL,
					DirectPath:    &directPath,
					MediaKey:      mediaKey,
					FileEncSHA256: fileEncSHA256,
					FileSHA256:    fileSHA256,
					FileLength:    &fileLength,
				}}
			default:
				// A voice note carries no caption at all, so there is
				// nothing in it an edit could correct.
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(EditMessageResponse{Success: false, Message: fmt.Sprintf(
					"a %s message has no caption to edit", mediaType)})
				return
			}
		}

		// An edit replaces the message whole here too, so a reply edited
		// into plain text would lose the quote bubble it was sent with.
		// Rebuild it from the quoted id recorded at send time -- after the
		// media branch above, which replaces body outright.
		if _, _, _, quotedID, _, found, qErr := messageStore.GetMessageForQuote(req.MessageID, req.Recipient); qErr != nil {
			logger.Warnf("Could not read %s in %s to keep its quote: %v", req.MessageID, req.Recipient, qErr)
		} else if found && quotedID != "" {
			attachQuote(body, buildQuoteContext(client, messageStore, chatJID, quotedID, logger), req.Message)
		}

		editMsg := client.BuildEdit(chatJID, types.MessageID(req.MessageID), body)
		_, err = client.SendMessage(context.Background(), chatJID, editMsg)
		if err != nil {
			logger.Warnf("Failed to edit message %s in chat %s: %v", req.MessageID, req.Recipient, err)
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(EditMessageResponse{Success: false, Message: fmt.Sprintf("Error editing message: %v", err)})
			return
		}

		// Keep the local row in step with what the chat now reads. Outgoing
		// messages are recorded at send time (see /api/send above), so an
		// edited reply would otherwise leave stale text behind in the store.
		// Best-effort: the edit already went out on the WhatsApp side.
		if err := messageStore.UpdateMessageContent(req.MessageID, req.Recipient, req.Message, time.Now().UTC()); err != nil {
			logger.Warnf("Edited message %s in chat %s but failed to update the stored copy: %v", req.MessageID, req.Recipient, err)
		}

		logger.Infof("Edited message %s in chat %s", req.MessageID, req.Recipient)
		json.NewEncoder(w).Encode(EditMessageResponse{Success: true, Message: fmt.Sprintf("Edited message %s", req.MessageID)})
	})

	// Handler for downloading media
	http.HandleFunc("/api/download", func(w http.ResponseWriter, r *http.Request) {
		// Only allow POST requests
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		// Parse the request body
		var req DownloadMediaRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}

		// Validate request
		if req.MessageID == "" || req.ChatJID == "" {
			http.Error(w, "Message ID and Chat JID are required", http.StatusBadRequest)
			return
		}

		// Download the media
		success, mediaType, filename, path, err := downloadMedia(client, messageStore, req.MessageID, req.ChatJID)

		// Set response headers
		w.Header().Set("Content-Type", "application/json")

		// Handle download result
		if !success || err != nil {
			errMsg := "Unknown error"
			if err != nil {
				errMsg = err.Error()
			}

			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(DownloadMediaResponse{
				Success: false,
				Message: fmt.Sprintf("Failed to download media: %s", errMsg),
			})
			return
		}

		// Send successful response
		json.NewEncoder(w).Encode(DownloadMediaResponse{
			Success:  true,
			Message:  fmt.Sprintf("Successfully downloaded %s media", mediaType),
			Filename: filename,
			Path:     path,
		})
	})

	// Handler for registering/listing/unregistering webhooks. POST registers
	// a URL to be called with a JSON payload on every new message; GET lists
	// current registrations; DELETE removes one. Registrations persist to
	// store/webhooks.json so they survive a bridge restart.
	http.HandleFunc("/api/webhooks", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")

		switch r.Method {
		case http.MethodGet:
			json.NewEncoder(w).Encode(WebhookResponse{
				Success:  true,
				Webhooks: webhookManager.List(),
			})

		case http.MethodPost:
			var req WebhookRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.URL == "" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(WebhookResponse{Success: false, Message: "url is required"})
				return
			}
			if err := webhookManager.Register(req.URL); err != nil {
				w.WriteHeader(http.StatusInternalServerError)
				json.NewEncoder(w).Encode(WebhookResponse{Success: false, Message: err.Error()})
				return
			}
			json.NewEncoder(w).Encode(WebhookResponse{
				Success:  true,
				Message:  "Webhook registered",
				Webhooks: webhookManager.List(),
			})

		case http.MethodDelete:
			var req WebhookRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.URL == "" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(WebhookResponse{Success: false, Message: "url is required"})
				return
			}
			removed, err := webhookManager.Unregister(req.URL)
			if err != nil {
				w.WriteHeader(http.StatusInternalServerError)
				json.NewEncoder(w).Encode(WebhookResponse{Success: false, Message: err.Error()})
				return
			}
			if !removed {
				w.WriteHeader(http.StatusNotFound)
				json.NewEncoder(w).Encode(WebhookResponse{Success: false, Message: "webhook not registered"})
				return
			}
			json.NewEncoder(w).Encode(WebhookResponse{
				Success:  true,
				Message:  "Webhook removed",
				Webhooks: webhookManager.List(),
			})

		default:
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		}
	})

	// Handler for pulling older history from the primary device, one chunk
	// per call. Anchored server-side on the oldest message already stored
	// for the chat, so a caller only has to repeat the call to keep going
	// back; the messages land in the store asynchronously, not in the
	// response.
	http.HandleFunc("/api/history", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		var req HistoryBackfillRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "Invalid request format", http.StatusBadRequest)
			return
		}

		w.Header().Set("Content-Type", "application/json")

		if req.ChatJID == "" {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(HistoryBackfillResponse{Message: "chat_jid is required"})
			return
		}
		if req.Count <= 0 {
			req.Count = 50 // whatsmeow's recommended chunk size
		}

		resp, err := requestHistorySync(client, messageStore, req.ChatJID, req.Count, logger)
		if err != nil {
			logger.Warnf("History backfill request for %s failed: %v", req.ChatJID, err)
			w.WriteHeader(http.StatusInternalServerError)
		}
		json.NewEncoder(w).Encode(resp)
	})

	// Start the server
	serverAddr := fmt.Sprintf("127.0.0.1:%d", port)
	fmt.Printf("Starting REST API server on %s...\n", serverAddr)

	// Run server in a goroutine so it doesn't block
	go func() {
		if err := http.ListenAndServe(serverAddr, nil); err != nil {
			fmt.Printf("REST API server error: %v\n", err)
		}
	}()
}

func main() {
	// Set up logger
	logger := waLog.Stdout("Client", "INFO", true)
	logger.Infof("Starting WhatsApp client...")

	// Create database connection for storing session data
	dbLog := waLog.Stdout("Database", "INFO", true)

	// Create directory for database if it doesn't exist
	if err := os.MkdirAll("store", 0755); err != nil {
		logger.Errorf("Failed to create store directory: %v", err)
		return
	}

	container, err := sqlstore.New(context.Background(), "sqlite3", "file:store/whatsapp.db?_foreign_keys=on", dbLog)
	if err != nil {
		logger.Errorf("Failed to connect to database: %v", err)
		return
	}

	// Get device store - This contains session information
	deviceStore, err := container.GetFirstDevice(context.Background())
	if err != nil {
		if err == sql.ErrNoRows {
			// No device exists, create one
			deviceStore = container.NewDevice()
			logger.Infof("Created new device")
		} else {
			logger.Errorf("Failed to get device: %v", err)
			return
		}
	}

	// Create client instance
	client := whatsmeow.NewClient(deviceStore, logger)
	if client == nil {
		logger.Errorf("Failed to create WhatsApp client")
		return
	}

	// Initialize message store
	messageStore, err := NewMessageStore()
	if err != nil {
		logger.Errorf("Failed to initialize message store: %v", err)
		return
	}
	defer messageStore.Close()

	// Initialize webhook manager (registrations persist across restarts)
	webhookManager := NewWebhookManager("store/webhooks.json")

	// Setup event handling for messages and history sync
	client.AddEventHandler(func(evt interface{}) {
		switch v := evt.(type) {
		case *events.Message:
			// Process regular messages
			handleMessage(client, messageStore, webhookManager, v, logger)

		case *events.HistorySync:
			// Process history sync events
			handleHistorySync(client, messageStore, v, logger)

		case *events.Connected:
			logger.Infof("Connected to WhatsApp")

		case *events.LoggedOut:
			logger.Warnf("Device logged out, please scan QR code to log in again")
		}
	})

	// Create channel to track connection success
	connected := make(chan bool, 1)

	// Connect to WhatsApp
	if client.Store.ID == nil {
		// No ID stored, this is a new client, need to pair with phone
		qrChan, _ := client.GetQRChannel(context.Background())
		err = client.Connect()
		if err != nil {
			logger.Errorf("Failed to connect: %v", err)
			return
		}

		// Print QR code for pairing with phone
		for evt := range qrChan {
			if evt.Event == "code" {
				fmt.Println("\nScan this QR code with your WhatsApp app:")
				qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stdout)
				fmt.Printf("\nRaw QR code data (paste into any QR generator if scanning the terminal art fails): %s\n", evt.Code)
			} else if evt.Event == "success" {
				connected <- true
				break
			}
		}

		// Wait for connection
		select {
		case <-connected:
			fmt.Println("\nSuccessfully connected and authenticated!")
		case <-time.After(3 * time.Minute):
			logger.Errorf("Timeout waiting for QR code scan")
			return
		}
	} else {
		// Already logged in, just connect
		err = client.Connect()
		if err != nil {
			logger.Errorf("Failed to connect: %v", err)
			return
		}
		connected <- true
	}

	// Wait a moment for connection to stabilize
	time.Sleep(2 * time.Second)

	if !client.IsConnected() {
		logger.Errorf("Failed to establish stable connection")
		return
	}

	fmt.Println("\n✓ Connected to WhatsApp! Type 'help' for commands.")

	// Start REST API server
	startRESTServer(client, messageStore, webhookManager, 8080, logger)

	// Create a channel to keep the main goroutine alive
	exitChan := make(chan os.Signal, 1)
	signal.Notify(exitChan, syscall.SIGINT, syscall.SIGTERM)

	fmt.Println("REST server is running. Press Ctrl+C to disconnect and exit.")

	// Wait for termination signal
	<-exitChan

	fmt.Println("Disconnecting...")
	// Disconnect client
	client.Disconnect()
}

// GetChatName determines the appropriate name for a chat based on JID and other info
func GetChatName(client *whatsmeow.Client, messageStore *MessageStore, jid types.JID, chatJID string, conversation interface{}, sender string, logger waLog.Logger) string {
	// First, check if chat already exists in database with a name
	var existingName string
	err := messageStore.db.QueryRow("SELECT name FROM chats WHERE jid = ?", chatJID).Scan(&existingName)
	if err == nil && existingName != "" {
		// Chat exists with a name, use that
		logger.Infof("Using existing chat name for %s: %s", chatJID, existingName)
		return existingName
	}

	// Need to determine chat name
	var name string

	if jid.Server == "g.us" {
		// This is a group chat
		logger.Infof("Getting name for group: %s", chatJID)

		// Use conversation data if provided (from history sync)
		if conversation != nil {
			// Extract name from conversation if available
			// This uses type assertions to handle different possible types
			var displayName, convName *string
			// Try to extract the fields we care about regardless of the exact type
			v := reflect.ValueOf(conversation)
			if v.Kind() == reflect.Ptr && !v.IsNil() {
				v = v.Elem()

				// Try to find DisplayName field
				if displayNameField := v.FieldByName("DisplayName"); displayNameField.IsValid() && displayNameField.Kind() == reflect.Ptr && !displayNameField.IsNil() {
					dn := displayNameField.Elem().String()
					displayName = &dn
				}

				// Try to find Name field
				if nameField := v.FieldByName("Name"); nameField.IsValid() && nameField.Kind() == reflect.Ptr && !nameField.IsNil() {
					n := nameField.Elem().String()
					convName = &n
				}
			}

			// Use the name we found
			if displayName != nil && *displayName != "" {
				name = *displayName
			} else if convName != nil && *convName != "" {
				name = *convName
			}
		}

		// If we didn't get a name, try group info
		if name == "" {
			groupInfo, err := client.GetGroupInfo(context.Background(), jid)
			if err == nil && groupInfo.Name != "" {
				name = groupInfo.Name
			} else {
				// Fallback name for groups
				name = fmt.Sprintf("Group %s", jid.User)
			}
		}

		logger.Infof("Using group name: %s", name)
	} else {
		// This is an individual contact
		logger.Infof("Getting name for contact: %s", chatJID)

		// Just use contact info (full name)
		contact, err := client.Store.Contacts.GetContact(context.Background(), jid)
		if err == nil && contact.FullName != "" {
			name = contact.FullName
		} else if sender != "" {
			// Fallback to sender
			name = sender
		} else {
			// Last fallback to JID
			name = jid.User
		}

		logger.Infof("Using contact name: %s", name)
	}

	return name
}

// Handle history sync events
func handleHistorySync(client *whatsmeow.Client, messageStore *MessageStore, historySync *events.HistorySync, logger waLog.Logger) {
	// The sync type matters when reading the log: RECENT/FULL arrive on their
	// own at pairing time, ON_DEMAND is a reply to /api/history.
	fmt.Printf("Received %s history sync event with %d conversations\n",
		historySync.Data.GetSyncType(), len(historySync.Data.Conversations))

	syncedCount := 0
	for _, conversation := range historySync.Data.Conversations {
		// Parse JID from the conversation
		if conversation.ID == nil {
			continue
		}

		chatJID := *conversation.ID

		// Try to parse the JID
		jid, err := types.ParseJID(chatJID)
		if err != nil {
			logger.Warnf("Failed to parse JID %s: %v", chatJID, err)
			continue
		}

		// Get appropriate chat name by passing the history sync conversation directly
		name := GetChatName(client, messageStore, jid, chatJID, conversation, "", logger)

		// Process messages
		messages := conversation.Messages
		if len(messages) > 0 {
			// Update chat with latest message timestamp
			latestMsg := messages[0]
			if latestMsg == nil || latestMsg.Message == nil {
				continue
			}

			// Get timestamp from message info
			timestamp := time.Time{}
			if ts := latestMsg.Message.GetMessageTimestamp(); ts != 0 {
				timestamp = time.Unix(int64(ts), 0)
			} else {
				continue
			}

			messageStore.StoreChat(chatJID, name, timestamp)

			// Store messages
			for _, msg := range messages {
				if msg == nil || msg.Message == nil {
					continue
				}

				// If this history entry is an edit of a previously synced
				// message, update the existing row in place instead of
				// inserting a new one for the wrapping protocol message.
				if msg.Message.Message != nil {
					if originalMessageID, newContent, isEdit := extractEditInfo(msg.Message.Message); isEdit {
						editedAt := time.Time{}
						if ts := msg.Message.GetMessageTimestamp(); ts != 0 {
							editedAt = time.Unix(int64(ts), 0)
						}
						if err := messageStore.UpdateMessageContent(originalMessageID, chatJID, newContent, editedAt); err != nil {
							logger.Warnf("Failed to update edited message %s from history sync: %v", originalMessageID, err)
						}
						continue
					}
				}

				// Extract text content
				var content string
				if msg.Message.Message != nil {
					if conv := msg.Message.Message.GetConversation(); conv != "" {
						content = conv
					} else if ext := msg.Message.Message.GetExtendedTextMessage(); ext != nil {
						content = ext.GetText()
					} else {
						content = extractMediaCaption(msg.Message.Message)
					}
				}

				// Extract media info
				var mediaType, filename, url, directPath string
				var mediaKey, fileSHA256, fileEncSHA256 []byte
				var fileLength uint64

				var quotedMessageID string
				if msg.Message.Message != nil {
					mediaType, filename, url, directPath, mediaKey, fileSHA256, fileEncSHA256, fileLength = extractMediaInfo(msg.Message.Message)
					quotedMessageID = extractQuotedMessageID(msg.Message.Message)
				}

				// Log the message content for debugging
				logger.Infof("Message content: %v, Media Type: %v", content, mediaType)

				// Skip messages with no content and no media
				if content == "" && mediaType == "" {
					continue
				}

				// Determine sender
				var sender string
				isFromMe := false
				if msg.Message.Key != nil {
					if msg.Message.Key.FromMe != nil {
						isFromMe = *msg.Message.Key.FromMe
					}
					if !isFromMe && msg.Message.Key.Participant != nil && *msg.Message.Key.Participant != "" {
						sender = *msg.Message.Key.Participant
					} else if isFromMe {
						sender = client.Store.ID.User
					} else {
						sender = jid.User
					}
				} else {
					sender = jid.User
				}

				// Store message
				msgID := ""
				if msg.Message.Key != nil && msg.Message.Key.ID != nil {
					msgID = *msg.Message.Key.ID
				}

				// Get message timestamp
				timestamp := time.Time{}
				if ts := msg.Message.GetMessageTimestamp(); ts != 0 {
					timestamp = time.Unix(int64(ts), 0)
				} else {
					continue
				}

				err = messageStore.StoreMessage(
					msgID,
					chatJID,
					sender,
					content,
					timestamp,
					isFromMe,
					mediaType,
					filename,
					url,
					directPath,
					mediaKey,
					fileSHA256,
					fileEncSHA256,
					fileLength,
					quotedMessageID,
				)
				if err != nil {
					logger.Warnf("Failed to store history message: %v", err)
				} else {
					syncedCount++
					// Log successful message storage
					if mediaType != "" {
						logger.Infof("Stored message: [%s] %s -> %s: [%s: %s] %s",
							timestamp.Format("2006-01-02 15:04:05"), sender, chatJID, mediaType, filename, content)
					} else {
						logger.Infof("Stored message: [%s] %s -> %s: %s",
							timestamp.Format("2006-01-02 15:04:05"), sender, chatJID, content)
					}
				}
			}
		}
	}

	fmt.Printf("History sync complete (%s). Stored %d messages.\n",
		historySync.Data.GetSyncType(), syncedCount)
}

// Ask the primary device for the chunk of messages immediately before the
// oldest one stored for a chat. The reply is asynchronous: it arrives as an
// events.HistorySync of type ON_DEMAND and is written to the store by
// handleHistorySync, so a caller walking further back has to wait for the
// store to grow and then ask again against the new oldest message.
func requestHistorySync(client *whatsmeow.Client, messageStore *MessageStore, chatJID string, count int, logger waLog.Logger) (HistoryBackfillResponse, error) {
	if client == nil || !client.IsConnected() {
		return HistoryBackfillResponse{Message: "Not connected to WhatsApp"}, fmt.Errorf("not connected")
	}
	if client.Store.ID == nil {
		return HistoryBackfillResponse{Message: "Not logged in"}, fmt.Errorf("not logged in")
	}

	jid, err := types.ParseJID(chatJID)
	if err != nil {
		return HistoryBackfillResponse{Message: fmt.Sprintf("Error parsing JID: %v", err)}, err
	}

	id, isFromMe, timestamp, found, err := messageStore.GetOldestMessage(chatJID)
	if err != nil {
		return HistoryBackfillResponse{Message: fmt.Sprintf("Error reading the store: %v", err)}, err
	}
	if !found {
		// Nothing stored means nothing to anchor on. The phone will only
		// serve messages before a message it can be told the ID of.
		return HistoryBackfillResponse{Message: "No stored message for this chat to anchor the request on"}, nil
	}

	info := &types.MessageInfo{
		MessageSource: types.MessageSource{
			Chat:     jid,
			IsFromMe: isFromMe,
			IsGroup:  jid.Server == types.GroupServer,
		},
		ID:        types.MessageID(id),
		Timestamp: timestamp,
	}

	historyMsg := client.BuildHistorySyncRequest(info, count)
	if historyMsg == nil {
		return HistoryBackfillResponse{Message: "Failed to build the history sync request"}, fmt.Errorf("failed to build request")
	}

	if _, err := client.SendPeerMessage(context.Background(), historyMsg); err != nil {
		return HistoryBackfillResponse{Message: fmt.Sprintf("Error requesting history: %v", err)}, err
	}

	logger.Infof("Requested %d messages before %s (%s) in %s", count, id, timestamp.Format("2006-01-02 15:04:05"), chatJID)
	return HistoryBackfillResponse{
		Success:    true,
		Message:    fmt.Sprintf("Requested %d messages before %s in %s", count, timestamp.Format("2006-01-02 15:04:05"), chatJID),
		AnchorID:   id,
		AnchorTime: timestamp.Format(time.RFC3339),
		Count:      count,
	}, nil
}

// analyzeOggOpus tries to extract duration and generate a simple waveform from an Ogg Opus file
func analyzeOggOpus(data []byte) (duration uint32, waveform []byte, err error) {
	// Try to detect if this is a valid Ogg file by checking for the "OggS" signature
	// at the beginning of the file
	if len(data) < 4 || string(data[0:4]) != "OggS" {
		return 0, nil, fmt.Errorf("not a valid Ogg file (missing OggS signature)")
	}

	// Parse Ogg pages to find the last page with a valid granule position
	var lastGranule uint64
	var sampleRate uint32 = 48000 // Default Opus sample rate
	var preSkip uint16 = 0
	var foundOpusHead bool

	// Scan through the file looking for Ogg pages
	for i := 0; i < len(data); {
		// Check if we have enough data to read Ogg page header
		if i+27 >= len(data) {
			break
		}

		// Verify Ogg page signature
		if string(data[i:i+4]) != "OggS" {
			// Skip until next potential page
			i++
			continue
		}

		// Extract header fields
		granulePos := binary.LittleEndian.Uint64(data[i+6 : i+14])
		pageSeqNum := binary.LittleEndian.Uint32(data[i+18 : i+22])
		numSegments := int(data[i+26])

		// Extract segment table
		if i+27+numSegments >= len(data) {
			break
		}
		segmentTable := data[i+27 : i+27+numSegments]

		// Calculate page size
		pageSize := 27 + numSegments
		for _, segLen := range segmentTable {
			pageSize += int(segLen)
		}

		// Check if we're looking at an OpusHead packet (should be in first few pages)
		if !foundOpusHead && pageSeqNum <= 1 {
			// Look for "OpusHead" marker in this page
			pageData := data[i : i+pageSize]
			headPos := bytes.Index(pageData, []byte("OpusHead"))
			if headPos >= 0 && headPos+12 < len(pageData) {
				// Found OpusHead, extract sample rate and pre-skip
				// OpusHead format: Magic(8) + Version(1) + Channels(1) + PreSkip(2) + SampleRate(4) + ...
				headPos += 8 // Skip "OpusHead" marker
				// PreSkip is 2 bytes at offset 10
				if headPos+12 <= len(pageData) {
					preSkip = binary.LittleEndian.Uint16(pageData[headPos+10 : headPos+12])
					sampleRate = binary.LittleEndian.Uint32(pageData[headPos+12 : headPos+16])
					foundOpusHead = true
					fmt.Printf("Found OpusHead: sampleRate=%d, preSkip=%d\n", sampleRate, preSkip)
				}
			}
		}

		// Keep track of last valid granule position
		if granulePos != 0 {
			lastGranule = granulePos
		}

		// Move to next page
		i += pageSize
	}

	if !foundOpusHead {
		fmt.Println("Warning: OpusHead not found, using default values")
	}

	// Calculate duration based on granule position
	if lastGranule > 0 {
		// Formula for duration: (lastGranule - preSkip) / sampleRate
		durationSeconds := float64(lastGranule-uint64(preSkip)) / float64(sampleRate)
		duration = uint32(math.Ceil(durationSeconds))
		fmt.Printf("Calculated Opus duration from granule: %f seconds (lastGranule=%d)\n",
			durationSeconds, lastGranule)
	} else {
		// Fallback to rough estimation if granule position not found
		fmt.Println("Warning: No valid granule position found, using estimation")
		durationEstimate := float64(len(data)) / 2000.0 // Very rough approximation
		duration = uint32(durationEstimate)
	}

	// Make sure we have a reasonable duration (at least 1 second, at most 300 seconds)
	if duration < 1 {
		duration = 1
	} else if duration > 300 {
		duration = 300
	}

	// Generate waveform
	waveform = placeholderWaveform(duration)

	fmt.Printf("Ogg Opus analysis: size=%d bytes, calculated duration=%d sec, waveform=%d bytes\n",
		len(data), duration, len(waveform))

	return duration, waveform, nil
}

// min returns the smaller of x or y
func min(x, y int) int {
	if x < y {
		return x
	}
	return y
}

// placeholderWaveform generates a synthetic waveform for WhatsApp voice messages
// that appears natural with some variability based on the duration
func placeholderWaveform(duration uint32) []byte {
	// WhatsApp expects a 64-byte waveform for voice messages
	const waveformLength = 64
	waveform := make([]byte, waveformLength)

	// Seed the random number generator for consistent results with the same duration
	rand.Seed(int64(duration))

	// Create a more natural looking waveform with some patterns and variability
	// rather than completely random values

	// Base amplitude and frequency - longer messages get faster frequency
	baseAmplitude := 35.0
	frequencyFactor := float64(min(int(duration), 120)) / 30.0

	for i := range waveform {
		// Position in the waveform (normalized 0-1)
		pos := float64(i) / float64(waveformLength)

		// Create a wave pattern with some randomness
		// Use multiple sine waves of different frequencies for more natural look
		val := baseAmplitude * math.Sin(pos*math.Pi*frequencyFactor*8)
		val += (baseAmplitude / 2) * math.Sin(pos*math.Pi*frequencyFactor*16)

		// Add some randomness to make it look more natural
		val += (rand.Float64() - 0.5) * 15

		// Add some fade-in and fade-out effects
		fadeInOut := math.Sin(pos * math.Pi)
		val = val * (0.7 + 0.3*fadeInOut)

		// Center around 50 (typical voice baseline)
		val = val + 50

		// Ensure values stay within WhatsApp's expected range (0-100)
		if val < 0 {
			val = 0
		} else if val > 100 {
			val = 100
		}

		waveform[i] = byte(val)
	}

	return waveform
}
