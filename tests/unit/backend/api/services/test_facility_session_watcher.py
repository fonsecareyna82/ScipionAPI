"""Reading a session's first movie and watching its DATA folders, on files laid out as the microscope writes them."""
import datetime
import os
import shutil
from pathlib import Path

import pytest

from app.backend.api.services.facility_acquisition_reader import metadataFileOf, readAcquisition
from app.backend.api.services.facility_session_service import watchState
from app.backend.api.services.facility_session_watcher import (
    ATLAS_SCAN_SECONDS, isMovie, lastMovieAt, readFirstMovie, scanAtlas, scanFolder,
)

EPU = Path(__file__).resolve().parents[4] / "resources" / "epu"
# EPU 2.6 on a Glacios with a Falcon 3 (EMPIAR-11502)
IMAGE = "FoilHole_15867355_Data_12771432_12771434_20200417_031214"
FALCON = {"id": 11, "name": "Falcon 3", "metadataName": "BM-Falcon",
          "pixelSizes": [{"magnification": 92000, "pixelSize": 1.55}]}
CETA = {"id": 12, "name": "Ceta-D", "metadataName": "BM-Ceta", "pixelSizes": []}


def _epuData(root: Path, square: str = "GridSquare_12759259") -> Path:
    """A GridSquare's Data folder with the EMPIAR movie's metadata and an (empty) movie."""
    data = root / "Images-Disc1" / square / "Data"
    data.mkdir(parents=True)
    for name in os.listdir(EPU):
        if name.endswith(".xml"):
            shutil.copy(EPU / name, data / name)
    (data / (IMAGE + "_Fractions.mrc")).write_bytes(b"\0" * 64)
    return data


def test_TheFirstMoviesMetadataSaysWhatWasAcquiredWithTheDetectorsCalibration():
    acquisition = readAcquisition(EPU / (IMAGE + ".xml"), [CETA, FALCON])

    assert acquisition["format"] == "EPU XML (Falcon)" and acquisition["cameraName"] == "BM-Falcon"
    assert (acquisition["detectorId"], acquisition["detectorName"]) == (11, "Falcon 3")
    assert acquisition["voltageKv"] == 200 and acquisition["magnification"] == 92000
    assert acquisition["nominalPixelSize"] == pytest.approx(1.5678, abs=1e-4)
    assert acquisition["pixelSize"] == 1.55 and acquisition["pixelCalibrated"]
    # EPU 2.6 gives the frames only in the movie's _Fractions.xml
    assert acquisition["frames"] == 13 and acquisition["statuses"]["frames"] == "DIRECT"
    # Without DoseOnSample the dose on the sample is not guessed: only the dose at the camera is known
    assert acquisition["totalDose"] is None and acquisition["cameraDose"] > 30
    assert any("DoseOnSample" in warning for warning in acquisition["warnings"])
    assert acquisition["instrument"] == "GLACIOS-9951664"


def test_TheDetectorTheStaffGaveIsTheOneCalibrated():
    other = dict(FALCON, id=13, name="Falcon 4i", metadataName="", pixelSizes=[{"magnification": 92000, "pixelSize": 1.6}])

    acquisition = readAcquisition(EPU / (IMAGE + ".xml"), [FALCON, other], detectorId=13)

    assert acquisition["detectorName"] == "Falcon 4i" and acquisition["pixelSize"] == 1.6


def test_ACalibrationFarFromEPUsPixelIsNotOne():
    # The Talos' 1.14 A at 92000x on a movie of a Glacios (EPU: 1.568 A)
    talos = dict(FALCON, pixelSizes=[{"magnification": 92000, "pixelSize": 1.14}])

    acquisition = readAcquisition(EPU / (IMAGE + ".xml"), [talos])

    assert not acquisition["pixelCalibrated"] and acquisition["pixelSize"] == pytest.approx(1.5678, abs=1e-4)
    assert any("was not used" in warning and "Falcon 3" in warning for warning in acquisition["warnings"])
    assert acquisition["cameraDose"] == pytest.approx(30.84, abs=0.01)


def test_WithoutACalibrationTheNominalPixelStays():
    acquisition = readAcquisition(EPU / (IMAGE + ".xml"), [])

    assert acquisition["detectorId"] is None and not acquisition["pixelCalibrated"]
    assert acquisition["pixelSize"] == pytest.approx(1.5678, abs=1e-4)


def test_ASerialEMMovieIsReadFromItsMdoc(tmp_path):
    movie = tmp_path / "TS_01_001_-3.0.tif"
    movie.write_bytes(b"")
    (tmp_path / "TS_01_001_-3.0.tif.mdoc").write_text(
        "PixelSpacing = 0.84\nVoltage = 300\nMagnification = 105000\nNumSubFrames = 10\nExposureTime = 1.2\n"
        "ExposureDose = 3.0\n")

    acquisition = readAcquisition(metadataFileOf(movie), [])

    assert acquisition["format"] == "SerialEM MDOC"
    assert (acquisition["pixelSize"], acquisition["voltageKv"], acquisition["frames"]) == (0.84, 300, 10)
    assert acquisition["totalDose"] == 3.0 and acquisition["dosePerFrame"] == pytest.approx(0.3)


@pytest.mark.parametrize("name, movie", [
    ("FoilHole_1_Data_2_3_20200417_031214_Fractions.mrc", True),
    ("FoilHole_1_Data_2_3_20200417_031214_Fractions.tiff", True),
    ("FoilHole_1_Data_2_3_20200417_031214_EER.eer", True),
    ("TS_01_001_-3.0.tif", True),
    # The integrated image, its metadata and thumbnail, and gain references
    ("FoilHole_1_Data_2_3_20200417_031214.mrc", False),
    ("FoilHole_1_Data_2_3_20200417_031214_Fractions.xml", False),
    ("FoilHole_1_Data_2_3_20200417_031214.jpg", False),
    ("CountRef_TS_01.tif", False),
    ("gain_20200417.tiff", False),
])
def test_MoviesAreTheFractionsAndTheMovieFormats(name, movie):
    assert isMovie(name) is movie


def test_ADataFolderIsCountedAndOnlyItsChangedFoldersAreReadAgain(tmp_path):
    root = tmp_path / "S_DATA_01"
    data = _epuData(root)
    (data / "FoilHole_2_Data_2_3_20200417_031400_Fractions.mrc").write_bytes(b"\0" * 36)

    first = scanFolder(root, {}, now=1000.0)
    assert (first["exists"], first["count"], first["bytes"]) == (True, 2, 100)
    assert first["first"].endswith(IMAGE + "_Fractions.mrc") or first["first"].endswith("_031400_Fractions.mrc")

    # A folder whose modification time did not change is not read again
    state = first["state"]
    state["folders"]["Images-Disc1/GridSquare_12759259/Data"]["count"] = 7
    again = scanFolder(root, state, now=1010.0)
    assert again["count"] == 7
    # ... unless the last full look is too old
    assert scanFolder(root, state, now=1000.0 + 601)["count"] == 2


def test_MoviesInTheFolderItselfCountTooAndAMissingFolderIsSaid(tmp_path):
    root = tmp_path / "S_DATA_02"
    root.mkdir()
    (root / "TS_01_001_-3.0.tif").write_bytes(b"\0" * 10)

    assert scanFolder(root, {}, now=1.0)["count"] == 1
    missing = scanFolder(tmp_path / "S_DATA_03", {}, now=1.0)
    assert (missing["exists"], missing["count"], missing["state"]) == (False, 0, {"exists": False})


@pytest.mark.parametrize("session, dataset, state", [
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"movieCount": 5, "minutesSinceLastMovie": 2}, "receiving"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"movieCount": 5, "minutesSinceLastMovie": 45}, "stalled"),
    ({"status": "finished", "offloadPath": "/mnt"}, {"movieCount": 5, "minutesSinceLastMovie": 600}, "acquired"),
    ({"status": "planned", "offloadPath": "/mnt"}, {"movieCount": 0}, "idle"),
    ({"status": "acquiring", "offloadPath": ""}, {"movieCount": 0}, "noOffload"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"movieCount": 0, "scannedAt": None}, "pending"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"movieCount": 0, "scannedAt": "t", "folderFound": False}, "noFolder"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"movieCount": 0, "scannedAt": "t", "folderFound": True}, "waiting"),
])
def test_EachDataSaysWhereItsAcquisitionIs(session, dataset, state):
    assert watchState(session, dict(dataset, kind="data")) == state


@pytest.mark.parametrize("session, dataset, state", [
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"atlas": {"files": 12}}, "atlasFound"),
    ({"status": "finished", "offloadPath": "/mnt"}, {"atlas": {"files": 12}}, "atlasFound"),
    ({"status": "finished", "offloadPath": "/mnt"}, {"scannedAt": "t", "folderFound": False}, None),
    ({"status": "acquiring", "offloadPath": ""}, {}, "noOffload"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"scannedAt": None}, "pending"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"scannedAt": "t", "folderFound": False}, "noFolder"),
    ({"status": "acquiring", "offloadPath": "/mnt"}, {"scannedAt": "t", "folderFound": True,
                                                      "atlas": {"files": 0}}, "waiting"),
])
def test_TheAtlasSaysWhetherTheMicroscopeMadeIt(session, dataset, state):
    assert watchState(session, dict(dataset, kind="atlas")) == state


def test_AnAtlasFolderIsCountedAndLookedAtAgainOnlyNowAndThen(tmp_path):
    root = tmp_path / "S_ATLAS"
    atlas = root / "Sample1" / "Atlas"
    atlas.mkdir(parents=True)
    (atlas / "Atlas_1.mrc").write_bytes(b"\0" * 100)
    (atlas / "Atlas_1.jpg").write_bytes(b"\0" * 20)
    (root / "ScreeningSession.dm").write_bytes(b"\0" * 5)

    found = scanAtlas(root, {}, now=1000.0)

    assert (found["exists"], found["files"], found["bytes"]) == (True, 3, 125)
    assert found["newestAt"] is not None
    # Found: not read again within ATLAS_SCAN_SECONDS, then read again
    assert scanAtlas(root, found, now=1000.0 + ATLAS_SCAN_SECONDS - 1) is None
    assert scanAtlas(root, found, now=1000.0 + ATLAS_SCAN_SECONDS)["files"] == 3
    # Not made yet: looked at every turn
    missing = scanAtlas(tmp_path / "T_ATLAS", {}, now=1000.0)
    assert missing == {"exists": False, "scannedAt": 1000.0}
    assert scanAtlas(tmp_path / "T_ATLAS", missing, now=1001.0) is not None


def test_ATomographyDataCountsTheTiltMoviesOfEachSeriesAndReadsItsMdoc(tmp_path):
    from app.backend.api.services.facility_session_watcher import _tiltSeriesMdoc

    root = tmp_path / "S_DATA_01"
    frames = root / "TS_01" / "frames"
    frames.mkdir(parents=True)
    for tilt in ("001_0.0", "002_3.0"):
        (frames / ("TS_01_%s.mrc" % tilt)).write_bytes(b"\0" * 8)
    (frames / "TS_01.mdoc").write_text("PixelSpacing = 1.6\nVoltage = 300\n")

    assert scanFolder(root, {}, now=1.0, technique="tomo")["count"] == 2
    # An .mrc is EPU's integrated image in a single particle DATA, not a movie
    assert scanFolder(root, {}, now=1.0)["count"] == 0
    assert _tiltSeriesMdoc(frames / "TS_01_001_0.0.mrc", root) == frames / "TS_01.mdoc"


def test_TheFacilitysToleranceDecidesWhetherACalibrationIsUsed():
    # The Glacios movie (EPU: 1.568 A) with a table 5 % off: used with the default 10 %, not with 3 %
    talos = dict(FALCON, pixelSizes=[{"magnification": 92000, "pixelSize": 1.49}])

    assert readAcquisition(EPU / (IMAGE + ".xml"), [talos])["pixelCalibrated"]
    assert not readAcquisition(EPU / (IMAGE + ".xml"), [talos], tolerance=0.03)["pixelCalibrated"]


def test_TheFacilitysStallMinutesDecideWhenADataIsStalled():
    session, dataset = {"status": "acquiring", "offloadPath": "/mnt"}, {"kind": "data", "movieCount": 5,
                                                                        "minutesSinceLastMovie": 30}

    assert watchState(session, dataset) == "stalled"
    assert watchState(session, dataset, stallMinutes=60) == "receiving"


def test_AMovieCopiedKeepingAnOldTimeIsNotTakenAsOld():
    utc = datetime.timezone.utc
    now = datetime.datetime(2026, 11, 7, 10, 0, tzinfo=utc).timestamp()
    old = datetime.datetime(2022, 5, 14, 21, 14, tzinfo=utc).timestamp()
    seen = datetime.datetime(2026, 11, 7, 9, 50, tzinfo=utc)

    # More movies than the last look: one came now, whatever the files' time says
    assert lastMovieAt({"count": 6, "newest": old}, {"movieCount": 5, "lastMovieAt": seen}, now).timestamp() == now
    # None new: when the last one was seen
    assert lastMovieAt({"count": 5, "newest": old}, {"movieCount": 5, "lastMovieAt": seen}, now) == seen
    # A newer file time than now (another clock) is kept
    later = now + 30
    assert lastMovieAt({"count": 1, "newest": later}, {"movieCount": 0}, now).timestamp() == later


def _serialEM(folder, gain):
    folder.mkdir(parents=True, exist_ok=True)
    movie = folder / "ja_0000.tif"
    movie.write_bytes(b"")
    (folder / "ja_0000.tif.mdoc").write_text(
        "PixelSpacing = 0.83\nVoltage = 300\nNumSubFrames = 10\nExposureDose = 8.0\nGainReference = %s\n" % gain)
    return movie


def test_TheGainSerialEMNamesIsFoundBesideTheMoviesOrInTheFolderAbove(tmp_path):
    data = tmp_path / "EMPIAR" / "org"
    movie = _serialEM(data, "CountCDSRef_ja_0000.mrc")
    assert readFirstMovie(movie, data, [], None)["gainFile"] is None
    (tmp_path / "EMPIAR" / "CountCDSRef_ja_0000.mrc").write_bytes(b"x")
    assert readFirstMovie(movie, data, [], None)["gainFile"] == str(tmp_path / "EMPIAR" / "CountCDSRef_ja_0000.mrc")
    (data / "CountCDSRef_ja_0000.mrc").write_bytes(b"x")
    assert readFirstMovie(movie, data, [], None)["gainFile"] == str(data / "CountCDSRef_ja_0000.mrc")


def test_WhenTheGainNamedIsNotThereTheNewestOfSerialEMsIsUsedAndSaid(tmp_path):
    movie = _serialEM(tmp_path, "CountCDSRef_ja_0000.mrc")
    for name in ("CountCDSRef_ja_0003.mrc", "CountCDSRef_ja_0007.mrc", "notes.mrc"):
        (tmp_path / name).write_bytes(b"x")
    acquisition = readFirstMovie(movie, tmp_path, [], None)
    assert acquisition["gainFile"] == str(tmp_path / "CountCDSRef_ja_0007.mrc")
    assert any("CountCDSRef_ja_0000.mrc" in warning and "is used" in warning for warning in acquisition["warnings"])
