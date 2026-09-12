"""Where the faces in a picture are, and the 68 points that describe one.

Two vendored models, both run through OpenCV, answer two different
questions. YuNet finds the faces: a box, a confidence, and the five obvious
landmarks (eyes, nose tip, mouth corners). The Kazemi ensemble-of-trees
regressor then fills in the classic 68-point iBUG outline inside a box YuNet
already found -- jaw, brows, eye rims, nose, lips.

The five points are enough to *place* a face, which is what `make-morph`'s
`align` block needs. The 68 are enough to describe its *shape*, which is
what its `points` list needs, and that list used to be typed out by hand
from a picture the writer could only squint at: twenty-odd coordinates per
image, then a render, then a look at the result, then a correction. Every
one of those rounds cost a model's whole context. A regressor does the same
job in sixty milliseconds and does not get bored halfway down the jawline.

Correspondence comes free and is the real prize. Point i of the 68 is the
same feature on every face there is, so running this over both pictures
yields two lists that already line up -- which is exactly the pairing a
morph needs, and exactly the part that was easiest to get subtly wrong by
hand.

It refuses rather than guesses. No face, several faces, or a weak detection
are all errors here, because a wrong landmark does not look like a failure:
the morph warps around the wrong place and quietly produces a smear.
"""

import os

# Set before cv2 is imported: the ONNX backend logs a harmless warning about
# graph targets, and a caller's stdout may be JSON somebody has to parse.
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
import cv2  # noqa: E402
import numpy as np  # noqa: E402

MODEL_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "models")
# MIT, from opencv_zoo -- small enough to keep in the repo.
FACE_MODEL = os.path.join(MODEL_DIR, "face_detection_yunet_2023mar.onnx")
# 69 MB, from opencv_3rdparty (the OpenCV project's own model host), so it is
# fetched once at install time rather than committed. See the README.
SHAPE_MODEL = os.path.join(MODEL_DIR, "face_landmark_model.dat")
SHAPE_MODEL_URL = (
    "https://raw.githubusercontent.com/opencv/opencv_3rdparty/"
    "contrib_face_alignment_20170818/face_landmark_model.dat"
)

# YuNet returns one row per face: box, then these five landmarks, then the
# score.
LANDMARKS = ("right_eye", "left_eye", "nose", "mouth_right", "mouth_left")

# The 68-point scheme, in the order the regressor returns them. Named here
# because a caller that wants to thin the list down -- the jaw but not the
# eye rims, say -- should be able to ask for parts by name instead of
# slicing magic numbers.
GROUPS = {
    "jaw": range(0, 17),
    "right_brow": range(17, 22),
    "left_brow": range(22, 27),
    "nose": range(27, 36),
    "right_eye": range(36, 42),
    "left_eye": range(42, 48),
    "mouth": range(48, 68),
}

# Detection runs on a bounded copy of the picture -- a 12 MP phone photo is
# both slow and no more accurate than a 1024px one.
WORK_SIZE = 1024

_shape_model = None


class FaceError(Exception):
    """Something a caller should print and exit on, not paper over."""


def _fail(msg):
    raise FaceError(msg)


class Picture:
    """One image, its faces, and their landmarks -- all in the coordinates of
    the original file, whatever size it was detected at.

    EXIF orientation is applied on the way in (OpenCV does it), so the
    numbers mean the same thing here as they do to anyone looking at the
    photo, and as they do to `make-morph`, which transposes too.
    """

    def __init__(self, path, min_score=0.6):
        img = cv2.imread(path)
        if img is None:
            _fail(f"not an image this can read: {path}")
        self.path = path
        self.image = img
        self.height, self.width = img.shape[:2]
        self.min_score = min_score

        self.scale = min(1.0, WORK_SIZE / max(self.height, self.width))
        self._small = (
            cv2.resize(img, (int(round(self.width * self.scale)),
                             int(round(self.height * self.scale))))
            if self.scale < 1.0 else img
        )
        self.every = self._detect()
        self.faces = [f for f in self.every if f["score"] >= min_score]

    def _detect(self):
        if not os.path.isfile(FACE_MODEL):
            _fail(f"face detection model missing: {FACE_MODEL} "
                  f"(see attachment_tools/README.md)")
        # score_threshold is set low and the filtering is done above, so a
        # weak detection can be reported as weak rather than vanishing into
        # "no face".
        det = cv2.FaceDetectorYN.create(
            FACE_MODEL, "", (self._small.shape[1], self._small.shape[0]),
            score_threshold=0.3, nms_threshold=0.3, top_k=50,
        )
        _, rows = det.detect(self._small)
        out = []
        for row in ([] if rows is None else rows):
            face = {
                "score": round(float(row[14]), 3),
                "box": [round(float(v) / self.scale) for v in row[0:4]],
                "_box": [float(v) for v in row[0:4]],  # detection-scale
            }
            for i, name in enumerate(LANDMARKS):
                face[name] = [round(float(row[4 + 2 * i]) / self.scale),
                              round(float(row[5 + 2 * i]) / self.scale)]
            out.append(face)

        # Biggest first: when a picture has a subject and a bystander, the
        # subject is nearly always the larger face, so face 0 is usually the
        # one meant.
        out.sort(key=lambda f: f["box"][2] * f["box"][3], reverse=True)
        for i, f in enumerate(out):
            f["index"] = i
        return out

    def pick(self, index=None, label=None):
        """The one face a caller meant, or an error saying why there isn't one.

        Refusing on several faces rather than taking the biggest is
        deliberate: a family photo with a bystander in it is exactly the
        case where a silent choice produces a morph of the wrong person.
        """
        label = label or os.path.basename(self.path)
        if not self.faces:
            if self.every:
                best = max(self.every, key=lambda f: f["score"])
                _fail(f"no face reached the {self.min_score} confidence floor "
                      f"in {label}; the strongest was {best['score']} at "
                      f"{best['box']}. Look at the picture and type the "
                      f"landmarks by hand, or lower the confidence floor if "
                      f"you can see it is really a face.")
            _fail(f"no face found in {label}. If there is one, it is too "
                  f"small, too turned or too dark for the detector -- look at "
                  f"the picture and type the landmarks by hand.")
        if index is not None:
            for f in self.faces:
                if f["index"] == index:
                    return f
            _fail(f"no face {index} in {label}; it has {len(self.faces)}:\n"
                  f"{describe(self.faces)}")
        if len(self.faces) > 1:
            _fail(f"{len(self.faces)} faces in {label} -- say which one:\n"
                  f"{describe(self.faces)}")
        return self.faces[0]

    def outline(self, face, groups=None):
        """The 68 points of one face, in this picture's own coordinates.

        `groups` names which parts of the scheme to return (see GROUPS);
        the default is all of it, which is what a morph wants -- a dense
        even spread triangulates better than a clever subset.
        """
        points = _fit(self._small, face["_box"])
        if groups is not None:
            keep = [i for g in groups for i in GROUPS[g]]
            points = [points[i] for i in keep]
        return [[round(x / self.scale), round(y / self.scale)] for x, y in points]


def _fit(img, box):
    """Run the shape regressor on one detection-scale box."""
    global _shape_model
    if _shape_model is None:
        if not os.path.isfile(SHAPE_MODEL):
            _fail(f"face landmark model missing: {SHAPE_MODEL} -- fetch it "
                  f"with\n  curl -sSL -o {SHAPE_MODEL} {SHAPE_MODEL_URL}\n"
                  f"(see attachment_tools/README.md)")
        if not hasattr(cv2, "face"):
            _fail("this OpenCV build has no `face` module: install "
                  "opencv-contrib-python-headless (see "
                  "attachment_tools/requirements.txt)")
        model = cv2.face.createFacemarkKazemi()
        model.loadModel(SHAPE_MODEL)
        _shape_model = model
    ok, found = _shape_model.fit(img, np.array([box], dtype=np.int32))
    if not ok or not len(found):
        _fail("the face landmark regressor found nothing inside a box the "
              "detector was sure about -- read the picture and type the "
              "points by hand")
    return [(float(x), float(y)) for x, y in np.asarray(found[0]).reshape(-1, 2)]


def describe(faces):
    """The one-line-per-face listing a refusal prints, so the caller can say
    which face it meant without going back to the picture."""
    return "\n".join(
        f"  face {f['index']}  score {f['score']}  box {f['box']}  "
        f"eyes {f['right_eye']} {f['left_eye']}"
        for f in faces
    )


def public(face):
    """A face dict without the private detection-scale box."""
    return {k: v for k, v in face.items() if not k.startswith("_")}
