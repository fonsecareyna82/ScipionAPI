# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
import json

import scipionapi_cli.release_check as releaseCheck
import scipionapi_cli.update as updateModule

PUBLISHED = {"version": "v4.0.0", "apiSha256": "aaa", "webSha256": "bbb", "publishedAt": "2026-12-04T14:46:06Z"}


def test_TheBuildIsToldByItsChecksumsEvenUnderTheSameVersion():
    same = {releaseCheck.INSTALLED_API_SHA_KEY: "aaa", releaseCheck.INSTALLED_WEB_SHA_KEY: "bbb"}
    assert releaseCheck.compare(same, PUBLISHED) == "current"
    other = {releaseCheck.INSTALLED_API_SHA_KEY: "aaa", releaseCheck.INSTALLED_WEB_SHA_KEY: "old"}
    assert releaseCheck.compare(other, PUBLISHED) == "newer"


def test_WithoutChecksumsTheDatesTell():
    assert releaseCheck.compare({releaseCheck.LAST_UPDATE_AT_KEY: "20261204T125358Z"}, PUBLISHED) == "newer"
    assert releaseCheck.compare({releaseCheck.LAST_UPDATE_AT_KEY: "20261205T090000Z"}, PUBLISHED) == "current"
    assert releaseCheck.compare({}, PUBLISHED) == "unknown"


def test_TheNewestReleaseIsReadFromGithubElseTheCnbServer(monkeypatch):
    manifest = {"latest": "v4.0.0", "releases": {"v4.0.0": {
        "api": {"file": "ScipionAPI-v4.0.0.zip", "sha256": "aaa"},
        "web": {"file": "ScipionWeb-v4.0.0-dist.zip", "sha256": "bbb"}, "generatedAt": "2026-12-04T14:46:06Z"}}}
    asked = []

    def githubDown(url, timeoutSec):
        asked.append(url)
        raise OSError("unreachable")

    def readJson(url, timeoutSec):
        asked.append(url)
        return manifest

    monkeypatch.setattr(updateModule, "_readUrlText", githubDown)
    monkeypatch.setattr(updateModule, "_readJsonUrl", readJson)
    monkeypatch.delenv("SCIPIONAPI_UPDATE_BASE_URL", raising=False)

    published = releaseCheck.publishedRelease({})

    assert published["apiSha256"] == "aaa" and published["publishedAt"] == "2026-12-04T14:46:06Z"
    assert "api.github.com" in asked[0] and asked[1].startswith(updateModule.DEFAULT_UPDATE_BASE_URL)


def test_TheMessageSaysWhatToDo():
    assert "A newer build of ScipionWeb v4.0.0 is available (published 2026-12-04 14:46 UTC)" in \
        releaseCheck.describe({**PUBLISHED, "state": "newer"})
    assert "up to date" in releaseCheck.describe({**PUBLISHED, "state": "current"})


def test_AnUpdateKnowsWhenItWouldInstallTheSameBuild():
    env = {releaseCheck.INSTALLED_API_SHA_KEY: "AAA", releaseCheck.INSTALLED_WEB_SHA_KEY: "bbb"}
    assert updateModule._sameBuild(env, True, True, "aaa", "bbb") is True
    assert updateModule._sameBuild(env, True, True, "aaa", "new") is False
    assert updateModule._sameBuild(env, False, True, None, "bbb") is True
    assert updateModule._sameBuild({}, True, True, "aaa", "bbb") is None
    assert updateModule._sameBuild(env, True, True, None, "bbb") is None


def test_TheAdministratorsAreToldOncePerNewerBuild(tmp_path, monkeypatch):
    from app.backend.api.services import notify_events, release_watch

    (tmp_path / ".env").write_text(f"{releaseCheck.INSTALLED_API_SHA_KEY}=old\n", encoding="utf-8")
    told = []
    monkeypatch.setattr(notify_events, "newBuildPublished", lambda db, summary: told.append(summary))
    result = {**PUBLISHED, "state": "newer"}

    assert release_watch.checkOnce(None, check=lambda installed: result, scipionHome=tmp_path) is True
    assert release_watch.checkOnce(None, check=lambda installed: result, scipionHome=tmp_path) is False
    newer = {**result, "apiSha256": "ccc"}
    assert release_watch.checkOnce(None, check=lambda installed: newer, scipionHome=tmp_path) is True
    assert release_watch.checkOnce(None, check=lambda installed: {**PUBLISHED, "state": "current"},
                                   scipionHome=tmp_path) is False
    assert len(told) == 2 and "A newer build" in told[0]
    assert json.loads((tmp_path / "updates" / release_watch.NOTIFIED_FILE).read_text())["key"].count("ccc") == 1
