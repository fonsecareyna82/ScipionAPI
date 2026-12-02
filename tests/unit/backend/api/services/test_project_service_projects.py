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

import importlib
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from app.backend.api.services.scipion_class_hierarchy import ScipionClassHierarchyResolver


class FakeCreatedProject:
    # fakeCreatedProject
    def __init__(self, projectPath):
        self.projectPath = Path(projectPath)
        self.comment = None
        self.mapperClosed = False

    def setComment(self, value):
        self.comment = value

    def getDbPath(self):
        return str(
            self.projectPath / "project.sqlite"
        )

    def closeMapper(self):
        self.mapperClosed = True


class FakeManager:
    # fakeManager
    def __init__(self, projectsRoot):
        self.PROJECTS = str(projectsRoot)
        self.createdProjects = []
        self.renamedProjects = []
        self.deletedProjects = []

    def getProjectPath(self, name):
        return str(Path(self.PROJECTS) / name)

    def createProject(self, name):
        projectPath = Path(
            self.getProjectPath(name)
        )

        projectPath.mkdir(
            parents=True,
            exist_ok=False,
        )

        (
                projectPath
                / "project.sqlite"
        ).touch()

        (
                projectPath
                / "settings.sqlite"
        ).touch()

        self.createdProjects.append(name)

        return FakeCreatedProject(
            projectPath
        )

    def renameProject(self, currentPath, newName):
        newPath = Path(self.getProjectPath(newName))
        os.rename(currentPath, str(newPath))
        self.renamedProjects.append(
            {
                "currentPath": currentPath,
                "newName": newName,
                "newPath": str(newPath),
            }
        )

    def deleteProject(self, projectPath):
        self.deletedProjects.append(projectPath)
        projectPathObj = Path(projectPath)
        if projectPathObj.exists():
            if projectPathObj.is_dir() and not projectPathObj.is_symlink():
                for child in projectPathObj.iterdir():
                    if child.is_dir():
                        for nested in child.rglob("*"):
                            if nested.is_file():
                                nested.unlink()
                        for nestedDir in sorted(child.rglob("*"), reverse=True):
                            if nestedDir.is_dir():
                                nestedDir.rmdir()
                        child.rmdir()
                    else:
                        child.unlink()
                projectPathObj.rmdir()
            else:
                projectPathObj.unlink()


class FakeMapper:
    # fakeMapper
    db = None

    def __init__(self):
        # The background measurer's last measures, by project id
        self.diskMeasures = {}
        self.projectsById = {}
        self.projectsListResult = []
        self.projectProtocolCounts = {}
        self.lastCountProjectProtocolsCall = None
        self.insertProjectResult = 101
        self.updateProjectResult = {
            "id": 1,
            "name": "/tmp/updated",
            "description": "updated description",
        }
        self.deleteProjectResult = True
        self.listProjectSharesResult = [
            {"userId": 2, "permission": "read"},
            {"userId": 3, "permission": "full"},
        ]
        self.revokeProjectShareResult = True
        self.shareProjectRows = [
            {
                "id": 700,
                "projectId": 1,
                "userId": 2,
                "permission": "read",
                "createdAt": "2026-04-15T10:00:00",
                "updatedAt": "2026-04-15T10:00:00",
            },
            {
                "id": 701,
                "projectId": 1,
                "userId": 3,
                "permission": "read",
                "createdAt": "2026-04-15T10:00:01",
                "updatedAt": "2026-04-15T10:00:01",
            },
        ]

        self.lastListProjectsCall = None
        self.lastInsertProjectCall = None
        self.lastGetProjectCall = None
        self.lastUpdateProjectCall = None
        self.lastDeleteProjectCall = None
        self.lastShareProjectWithUserCalls = []
        self.lastListProjectSharesCall = None
        self.lastRevokeProjectShareCall = None

    def listProjects(self, ownerId=None):
        self.lastListProjectsCall = {"ownerId": ownerId}
        return self.projectsListResult

    def countProjectProtocols(self, projectId):
        self.lastCountProjectProtocolsCall = {"projectId": projectId}
        return self.projectProtocolCounts.get(projectId, 0)

    def insertProject(
            self,
            ownerId,
            name,
            description,
            status,
    ):
        self.lastInsertProjectCall = {
            "ownerId": ownerId,
            "name": name,
            "description": description,
            "status": status,
        }

        projectId = self.insertProjectResult

        self.projectsById[
            (
                projectId,
                ownerId,
            )
        ] = {
            "id": projectId,
            "name": name,
            "description": description,
            "status": status,
            "ownerId": ownerId,
            "isOwner": True,
            "isShared": False,
            "permission": "owner",
        }

        return projectId

    def getProject(self, projectId, userId):
        self.lastGetProjectCall = {"projectId": projectId, "userId": userId}
        row = self.projectsById.get((projectId, userId))
        if row is None or "access" in row:
            return row
        # As the database answers: the owner manages it, a share gives its level
        shared = row.get("permission") if row.get("permission") in ("view", "work", "manage") else "work"
        return dict(row, access="manage" if row.get("ownerId") == userId else shared)

    def updateProject(self, projectId, userId, newPath, description):
        self.lastUpdateProjectCall = {
            "projectId": projectId,
            "userId": userId,
            "newPath": newPath,
            "description": description,
        }
        return self.updateProjectResult

    def deleteProject(self, projectId, userId):
        self.lastDeleteProjectCall = {"projectId": projectId, "userId": userId}
        return self.deleteProjectResult

    def markProjectDeleting(self, projectId, ownerId):
        self.lastDeleteProjectCall = {"projectId": projectId, "userId": ownerId}
        return self.deleteProjectResult

    def shareProjectWithUser(self, projectId, targetUserId, permission):
        self.lastShareProjectWithUserCalls.append(
            {
                "projectId": projectId,
                "targetUserId": targetUserId,
                "permission": permission,
            }
        )
        return self.shareProjectRows[len(self.lastShareProjectWithUserCalls) - 1]

    def listProjectShares(self, projectId):
        self.lastListProjectSharesCall = {"projectId": projectId}
        return self.listProjectSharesResult

    def revokeProjectShare(self, projectId, userId):
        self.lastRevokeProjectShareCall = {
            "projectId": projectId,
            "userId": userId,
        }
        return self.revokeProjectShareResult


class ProjectCreatePayload:
    # projectCreatePayload
    def __init__(self, name, description=None, status="active"):
        self.name = name
        self.description = description
        self.status = status


class ProjectUpdatePayload:
    # projectUpdatePayload
    def __init__(self, name=None, description=None, status=None):
        self.name = name
        self.description = description
        self.status = status


@pytest.fixture
def projectServiceModule(authTestEnv):
    # projectServiceModule
    return importlib.import_module("app.backend.api.services.project_service")


USER_FOLDER = "user"


@pytest.fixture
def service(projectServiceModule, tmp_path, monkeypatch):
    # service
    projectsRoot = tmp_path / "projects"
    projectsRoot.mkdir(parents=True, exist_ok=True)

    # New projects go into their owner's folder (chosen in the database, here always the same one)
    def userProjectsFolder(db, user, root):
        folder = Path(root) / USER_FOLDER
        folder.mkdir(exist_ok=True)
        return folder

    monkeypatch.setattr("app.backend.api.services.project_storage.userProjectsFolder", userProjectsFolder)

    instance = object.__new__(projectServiceModule.ProjectService)
    instance.manager = FakeManager(projectsRoot)
    instance.currentProject = None
    instance.tomoList = {}
    return instance


@pytest.fixture
def mapper(monkeypatch):
    # mapper
    fake = FakeMapper()
    monkeypatch.setattr("app.backend.mapper.storage_mapper.StoragePostgresqlMapper.usageOfProjects",
                        lambda self, projectIds: {projectId: fake.diskMeasures[projectId]
                                                  for projectId in projectIds if projectId in fake.diskMeasures})
    return fake


@pytest.fixture
def currentUser():
    # currentUser
    return {
        "id": 1,
        "email": "user@example.com",
        "role": "user",
        "permissions": ["files.download", "projects.create", "projects.share"],
    }


def test_CreateProjectSanitizesNameAndInsertsProject(service, mapper, currentUser):
    payload = ProjectCreatePayload(
        name="  my project / v1  ",
        description="demo project",
        status="active",
    )

    result = service.createProject(mapper, payload, currentUser)

    assert mapper.lastListProjectsCall == {"ownerId": 1}
    assert service.manager.createdProjects == ["my_project_v1"]
    assert mapper.lastInsertProjectCall == {
        "ownerId": 1,
        "name": os.path.join(service.manager.PROJECTS, USER_FOLDER, "my_project_v1"),
        "description": "demo project",
        "status": "active",
    }
    assert result["id"] == 101
    assert result["name"] == "my_project_v1"
    assert result["description"] == "demo project"
    assert result["status"] == "active"
    assert result["isOwner"] is True
    assert result["permission"] == "owner"
    assert result["projectOwnerId"] == 1
    assert result["thumbnailUrl"] == "/projects/101/thumbnail"

    createdProjectPath = (
            Path(
                service.manager.PROJECTS
            )
            / USER_FOLDER
            / "my_project_v1"
    )

    assert createdProjectPath.is_dir()

    assert not (
            createdProjectPath
            / "project.sqlite"
    ).exists()

    assert not (
            createdProjectPath
            / "settings.sqlite"
    ).exists()


def test_CreateProjectRejectsDuplicateSanitizedName(service, mapper, currentUser):
    mapper.projectsListResult = [{"name": "my_project_v1"}]
    payload = ProjectCreatePayload(name="my project / v1")

    with pytest.raises(HTTPException) as exc:
        service.createProject(mapper, payload, currentUser)

    assert exc.value.status_code == 400
    assert "sanitized name: 'my_project_v1'" in exc.value.detail


def test_CreateProjectRejectsFilesystemCollision(service, mapper, currentUser):
    existingPath = Path(service.manager.PROJECTS) / USER_FOLDER / "demo"
    existingPath.mkdir(parents=True, exist_ok=True)
    (existingPath / "notes.txt").write_text("someone's")

    payload = ProjectCreatePayload(name="demo")

    with pytest.raises(HTTPException) as exc:
        service.createProject(mapper, payload, currentUser)

    assert exc.value.status_code == 400
    assert "already exists in the file system" in exc.value.detail
    assert (existingPath / "notes.txt").exists()


def test_CreateProjectMovesAsideTheLeftoverOfADeletedProject(service, mapper, currentUser):
    """A deleted project's folder made again by its late work (empty runs, thumbnails) does not keep the name."""
    leftover = Path(service.manager.PROJECTS) / USER_FOLDER / "demo"
    (leftover / "Runs" / "000002_ProtImportMovies").mkdir(parents=True)
    (leftover / ".thumbnail_cache" / "v3" / "p2").mkdir(parents=True)
    (leftover / ".thumbnail_cache" / "v3" / "p2" / "movies.webp").write_bytes(b"x")

    try:
        service.createProject(mapper, ProjectCreatePayload(name="demo"), currentUser)
    except HTTPException as error:
        assert "already exists" not in str(error.detail)

    assert not (leftover / ".thumbnail_cache").exists()


def test_UpdateProjectReturns404WhenProjectMissing(service, mapper, currentUser):
    payload = ProjectUpdatePayload(name="renamed")

    with pytest.raises(HTTPException) as exc:
        service.updateProject(mapper, 1, currentUser, payload)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project not found"


def test_UpdateProjectReturns404WhenProjectPathMissingOnDisk(service, mapper, currentUser):
    missingPath = service.manager.getProjectPath("demo")
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "ownerId": 1,
        "name": missingPath,
        "description": "demo description",
    }

    payload = ProjectUpdatePayload(name="renamed")

    with pytest.raises(HTTPException) as exc:
        service.updateProject(mapper, 1, currentUser, payload)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project path not found on disk"


def test_UpdateProjectRejectsExternalImportedProjects(service, mapper, currentUser, tmp_path):
    externalPath = tmp_path / "external" / "demo"
    externalPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "ownerId": 1,
        "name": str(externalPath),
        "description": "demo description",
    }

    payload = ProjectUpdatePayload(name="renamed")

    with pytest.raises(HTTPException) as exc:
        service.updateProject(mapper, 1, currentUser, payload)

    assert exc.value.status_code == 422
    assert exc.value.detail == "Renaming external imported projects is not supported"


def test_UpdateProjectRenamesManagedProjectAndFallsBackDescription(service, mapper, currentUser):
    currentPath = Path(service.manager.getProjectPath("demo"))
    currentPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "ownerId": 1,
        "name": str(currentPath),
        "description": "old description",
    }

    payload = ProjectUpdatePayload(name="renamed project", description=None)

    result = service.updateProject(mapper, 1, currentUser, payload)

    # A project made before the users' folders is renamed where it is
    expectedNewPath = os.path.join(service.manager.PROJECTS, "renamed_project")
    assert os.path.isdir(expectedNewPath) and not currentPath.exists()
    assert mapper.lastUpdateProjectCall == {
        "projectId": 1,
        "userId": 1,
        "newPath": expectedNewPath,
        "description": "old description",
    }
    assert result == mapper.updateProjectResult


def test_UpdateProjectRenamesAProjectInsideItsOwnersFolder(service, mapper, currentUser):
    currentPath = Path(service.manager.PROJECTS) / USER_FOLDER / "demo"
    currentPath.mkdir(parents=True)
    mapper.projectsById[(1, 1)] = {"id": 1, "ownerId": 1, "name": str(currentPath), "description": ""}

    service.updateProject(mapper, 1, currentUser, ProjectUpdatePayload(name="renamed"))

    expectedNewPath = Path(service.manager.PROJECTS) / USER_FOLDER / "renamed"
    assert expectedNewPath.is_dir() and not currentPath.exists()
    assert mapper.lastUpdateProjectCall["newPath"] == str(expectedNewPath)


def test_UpdateProjectRenamesLinkedProjectUsingOsRename(service, mapper, currentUser, tmp_path):
    targetPath = tmp_path / "external-target"
    targetPath.mkdir(parents=True, exist_ok=True)

    linkPath = Path(service.manager.PROJECTS) / "linked-project"
    linkPath.symlink_to(targetPath, target_is_directory=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "ownerId": 1,
        "name": str(linkPath),
        "description": "linked description",
    }

    payload = ProjectUpdatePayload(name="renamed-link", description="new description")

    service.updateProject(mapper, 1, currentUser, payload)

    expectedNewPath = Path(service.manager.PROJECTS) / "renamed-link"
    assert linkPath.exists() is False
    assert expectedNewPath.is_symlink() is True
    assert mapper.lastUpdateProjectCall == {
        "projectId": 1,
        "userId": 1,
        "newPath": str(expectedNewPath),
        "description": "new description",
    }


@pytest.fixture
def scheduledRowDeletions(projectServiceModule, monkeypatch):
    scheduled = []
    monkeypatch.setattr(projectServiceModule, "scheduleProjectRowsDeletion", scheduled.append)
    return scheduled


def test_DeleteProjectHidesItAndDeletesItsRowsInTheBackground(service, mapper, currentUser, scheduledRowDeletions):
    managedPath = Path(service.manager.getProjectPath("big-project"))
    (managedPath / "Runs").mkdir(parents=True, exist_ok=True)
    mapper.projectsById[(7, 1)] = {"id": 7, "name": str(managedPath), "ownerId": 1}

    service.deleteProject(mapper, currentUser, 7)

    assert mapper.lastDeleteProjectCall == {"projectId": 7, "userId": 1}
    assert scheduledRowDeletions == [7]
    assert not managedPath.exists()


def test_DeleteProjectReturns404WhenProjectMissing(service, mapper, currentUser):
    with pytest.raises(HTTPException) as exc:
        service.deleteProject(mapper, currentUser, 1)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project not found"


def test_DeleteProjectUnregistersLinkedProjectAndRemovesSymlink(service, mapper, currentUser, tmp_path, scheduledRowDeletions):
    targetPath = tmp_path / "external-target"
    targetPath.mkdir(parents=True, exist_ok=True)

    linkPath = Path(service.manager.PROJECTS) / "linked-project"
    linkPath.symlink_to(targetPath, target_is_directory=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": str(linkPath),
        "ownerId": 1,
    }

    result = service.deleteProject(mapper, currentUser, 1)

    assert result == {"message": "Linked project unregistered successfully", "deletingInBackground": True}
    assert linkPath.exists() is False
    assert mapper.lastDeleteProjectCall == {"projectId": 1, "userId": 1}


def test_DeleteProjectUnregistersExternalProjectWithoutRemovingFolder(service, mapper, currentUser, tmp_path, scheduledRowDeletions):
    externalPath = tmp_path / "external-project"
    externalPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": str(externalPath),
        "ownerId": 1,
    }

    result = service.deleteProject(mapper, currentUser, 1)

    assert result == {"message": "Project unregistered successfully", "deletingInBackground": True}
    assert externalPath.exists() is True


def test_DeleteProjectReturnsSuccessWhenManagedFolderAlreadyMissing(service, mapper, currentUser, scheduledRowDeletions):
    managedPath = service.manager.getProjectPath("demo-missing")

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": managedPath,
        "ownerId": 1,
    }

    result = service.deleteProject(mapper, currentUser, 1)

    assert result == {"message": "Project deleted successfully", "deletingInBackground": True}


def test_DeleteProjectDeletesManagedFolder(service, mapper, currentUser, scheduledRowDeletions):
    managedPath = Path(service.manager.getProjectPath("demo-project"))
    managedPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": str(managedPath),
        "ownerId": 1,
    }

    result = service.deleteProject(mapper, currentUser, 1)

    assert result == {"message": "Project deleted successfully", "deletingInBackground": True}
    # Gone at once (moved to the trash), its files removed in the background.
    assert managedPath.exists() is False
    from app.backend.utils.background_delete import TRASH_FOLDER, waitForBackgroundDeletes
    waitForBackgroundDeletes(timeout=10)
    assert list((managedPath.parent / TRASH_FOLDER).iterdir()) == []


def test_ListProjectsBuildsComputedFields(service, mapper, currentUser, monkeypatch, tmp_path):
    storedPath = Path(service.manager.PROJECTS) / "demo-project"
    storedPath.mkdir(parents=True, exist_ok=True)

    runsPath = storedPath / "Runs"
    runsPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsListResult = [
        {
            "id": 1,
            "name": str(storedPath),
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 1,
        }
    ]

    mapper.diskMeasures[1] = {"projectId": 1, "totalBytes": 3 * 1024 ** 3, "measuredAt": "2026-04-15T12:00:00"}
    mapper.projectProtocolCounts[1] = 7
    monkeypatch.setattr(service, "countProtocols", lambda path: 999)
    monkeypatch.setattr(service, "_buildProjectThumbnailVersion", lambda **kwargs: "thumb-v1")

    result = service.listProjects(mapper, currentUser)

    assert result == [
        {
            "id": 1,
            "name": "demo-project",
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "status": "active",
            "protocolsCount": 7,
            "statusCounts": None,
            "diskUsage": "3.00 GB",
            "diskUsageBytes": 3 * 1024 ** 3,
            "diskUsageMeasuredAt": "2026-04-15T12:00:00",
            "isOwner": True,
            "isShared": False,
            "permission": "owner",
            "projectOwnerId": 1,
            "updatedAt": "2026-04-15T11:00:00",
            "thumbnailUrl": "/projects/1/thumbnail",
            "thumbnailRebuildUrl": "/projects/1/thumbnail/rebuild",
            "thumbnailItemsUrl": "/projects/1/thumbnail-items",
            "thumbnailVersion": "1:2026-04-15T11:00:00:7:postgresql",
        }
    ]
    assert mapper.lastCountProjectProtocolsCall == {"projectId": 1}


def test_ListProjectsCountsProtocolsByStatus(service, mapper, currentUser, monkeypatch):
    mapper.projectsListResult = [
        {
            "id": 1,
            "name": "/some/scipion/projects/demo-project",
            "description": "",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 1,
        }
    ]
    mapper.countProjectProtocolsByStatus = lambda projectId: {"running": 2, "failed": 1, "finished": 14}
    monkeypatch.setattr(service, "_buildProjectThumbnailVersion", lambda **kwargs: "thumb-v1")

    project = service.listProjects(mapper, currentUser)[0]

    # The project list says how its protocols are doing, and the total comes from the same query
    assert project["statusCounts"] == {"running": 2, "failed": 1, "finished": 14}
    assert project["protocolsCount"] == 17
    assert mapper.lastCountProjectProtocolsCall is None


def test_ListProjectsRaisesWhenPostgresqlProtocolCountFails(
    service,
    mapper,
    currentUser,
):
    mapper.projectsListResult = [
        {
            "id": 1,
            "name": "/some/scipion/projects/demo-project",
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 1,
        }
    ]

    def failCountProjectProtocols(projectId):
        raise RuntimeError("postgresql count failed")

    mapper.countProjectProtocols = failCountProjectProtocols

    with pytest.raises(HTTPException) as exc:
        service.listProjects(mapper, currentUser)

    assert exc.value.status_code == 500
    assert "Failed to count project protocols from PostgreSQL" in exc.value.detail


def test_ListProjectsKeepsSharedFlagsFromMapper(service, mapper, currentUser):
    mapper.projectsListResult = [
        {
            "id": 2,
            "name": "/some/scipion/projects/shared-project",
            "description": "shared description",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 99,
            "isOwner": False,
            "isShared": True,
            "permission": "read",
        }
    ]

    mapper.projectProtocolCounts[2] = 4

    result = service.listProjects(mapper, currentUser)

    assert result[0]["name"] == "shared-project"
    assert result[0]["protocolsCount"] == 4
    assert result[0]["isOwner"] is False
    assert result[0]["isShared"] is True
    assert result[0]["permission"] == "read"
    assert result[0]["projectOwnerId"] == 99
    assert result[0]["thumbnailVersion"] == "2:2026-04-15T11:00:00:4:postgresql"


def test_ShareProjectWithUserReturns404WhenProjectMissing(service, mapper, currentUser):
    with pytest.raises(HTTPException) as exc:
        service.shareProjectWithUser(
            mapper=mapper,
            projectId=1,
            currentUser=currentUser,
            targetUserIds=[2, 3],
            permission="view",
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project not found"


def test_ShareProjectWithUserDelegatesAndReturnsLastShareRow(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 1,
    }

    result = service.shareProjectWithUser(
        mapper=mapper,
        projectId=1,
        currentUser=currentUser,
        targetUserIds=[2, 3],
        permission="view",
    )

    assert mapper.lastShareProjectWithUserCalls == [
        {"projectId": 1, "targetUserId": 2, "permission": "view"},
        {"projectId": 1, "targetUserId": 3, "permission": "view"},
    ]
    assert result == {
        "id": 701,
        "projectId": 1,
        "userId": 3,
        "groupId": None,
        "permission": "read",
        "createdAt": "2026-04-15T10:00:01",
        "updatedAt": "2026-04-15T10:00:01",
    }


def test_ListProjectSharesReturns404WhenProjectMissing(service, mapper, currentUser):
    with pytest.raises(HTTPException) as exc:
        service.listProjectShares(mapper=mapper, projectId=1, currentUser=currentUser)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project not found or you are not the owner"


def test_ListProjectSharesReturnsMapperResult(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 1,
    }

    result = service.listProjectShares(mapper=mapper, projectId=1, currentUser=currentUser)

    assert result == mapper.listProjectSharesResult
    assert mapper.lastListProjectSharesCall == {"projectId": 1}


def test_RevokeProjectShareForUserReturns404WhenProjectMissing(service, mapper, currentUser):
    with pytest.raises(HTTPException) as exc:
        service.revokeProjectShareForUser(
            mapper=mapper,
            projectId=1,
            targetUserId=2,
            currentUser=currentUser,
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Project not found"


def test_RevokeProjectShareForUserReturns403WhenCurrentUserIsNotOwner(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 99,
    }

    with pytest.raises(HTTPException) as exc:
        service.revokeProjectShareForUser(
            mapper=mapper,
            projectId=1,
            targetUserId=2,
            currentUser=currentUser,
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "This needs manage access to the project"


def test_RevokeProjectShareForUserRejectsRemovingOwner(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 1,
    }

    with pytest.raises(HTTPException) as exc:
        service.revokeProjectShareForUser(
            mapper=mapper,
            projectId=1,
            targetUserId=1,
            currentUser=currentUser,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Owner cannot be removed from the project"


def test_RevokeProjectShareForUserReturns404WhenShareMissing(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 1,
    }
    mapper.revokeProjectShareResult = False

    with pytest.raises(HTTPException) as exc:
        service.revokeProjectShareForUser(
            mapper=mapper,
            projectId=1,
            targetUserId=2,
            currentUser=currentUser,
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Share entry not found"


def test_RevokeProjectShareForUserReturnsSuccess(service, mapper, currentUser):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": service.manager.getProjectPath("demo"),
        "ownerId": 1,
    }

    result = service.revokeProjectShareForUser(
        mapper=mapper,
        projectId=1,
        targetUserId=2,
        currentUser=currentUser,
    )

    assert result == {"success": True}
    assert mapper.lastRevokeProjectShareCall == {
        "projectId": 1,
        "userId": 2,
    }


def test_ListProjectsBuildsProjectOutFromPostgresqlOnly(
    service,
    mapper,
    currentUser,
    monkeypatch,
):
    mapper.projectsListResult = [
        {
            "id": 1,
            "name": "/some/scipion/projects/demo-project",
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 1,
            "isOwner": True,
            "isShared": False,
            "permission": "owner",
        }
    ]

    mapper.projectProtocolCounts[1] = 7

    def failFilesystemCall(*args, **kwargs):
        raise AssertionError("listProjects should not touch filesystem helpers")

    monkeypatch.setattr(service, "getProjectSize", failFilesystemCall)
    monkeypatch.setattr(service, "countProtocols", failFilesystemCall)
    monkeypatch.setattr(service, "_buildProjectThumbnailVersion", failFilesystemCall)

    result = service.listProjects(mapper, currentUser)

    assert result == [
        {
            "id": 1,
            "name": "demo-project",
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "status": "active",
            "protocolsCount": 7,
            "statusCounts": None,
            "diskUsage": None,
            "diskUsageBytes": None,
            "diskUsageMeasuredAt": None,
            "isOwner": True,
            "isShared": False,
            "permission": "owner",
            "projectOwnerId": 1,
            "updatedAt": "2026-04-15T11:00:00",
            "thumbnailUrl": "/projects/1/thumbnail",
            "thumbnailRebuildUrl": "/projects/1/thumbnail/rebuild",
            "thumbnailItemsUrl": "/projects/1/thumbnail-items",
            "thumbnailVersion": "1:2026-04-15T11:00:00:7:postgresql",
        }
    ]

    assert mapper.lastListProjectsCall == {"ownerId": 1}
    assert mapper.lastCountProjectProtocolsCall == {"projectId": 1}


def test_ListProjectsReadsTheStoredMeasuresWithoutWalkingTheFolders(
    service,
    mapper,
    currentUser,
    monkeypatch,
):
    mapper.projectsListResult = [
        {
            "id": 1,
            "name": "/some/scipion/projects/demo-project",
            "description": "demo description",
            "createdAt": "2026-04-15T10:00:00",
            "updatedAt": "2026-04-15T11:00:00",
            "status": "active",
            "ownerId": 1,
        }
    ]

    mapper.projectProtocolCounts[1] = 7

    def failGetProjectSize(path):
        raise AssertionError("listProjects should not walk the project folders")

    monkeypatch.setattr(service, "getProjectSize", failGetProjectSize)
    mapper.diskMeasures[1] = {"projectId": 1, "totalBytes": 512 * 1024 ** 2, "measuredAt": "2026-04-15T12:00:00"}

    result = service.listProjects(mapper, currentUser)

    assert result[0]["diskUsage"] == "0.50 GB" and result[0]["diskUsageBytes"] == 512 * 1024 ** 2
    assert result[0]["protocolsCount"] == 7


def test_GetProjectSummaryFromPostgresqlBuildsProjectOutWithoutLoadingRuntime(
    service,
    mapper,
    currentUser,
    monkeypatch,
):
    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": "/some/scipion/projects/demo-project",
        "description": "demo description",
        "createdAt": "2026-04-15T10:00:00",
        "updatedAt": "2026-04-15T11:00:00",
        "status": "active",
        "ownerId": 1,
        "isOwner": True,
        "isShared": False,
        "permission": "owner",
    }

    mapper.projectProtocolCounts[1] = 7

    monkeypatch.setattr(service, "getProjectSize", lambda path: 3 * 1024 ** 3)

    def failRuntimeLoad(*args, **kwargs):
        raise AssertionError(
            "getProjectSummaryFromPostgresql should not load runtime project"
        )

    monkeypatch.setattr(
        service,
        "_loadPostgresqlRuntimeProject",
        failRuntimeLoad,
    )

    result = service.getProjectSummaryFromPostgresql(
        mapper=mapper,
        projectId=1,
        currentUser=currentUser,
        includeDiskUsage=True,
    )

    assert mapper.lastGetProjectCall == {
        "projectId": 1,
        "userId": 1,
    }

    assert result == {
        "id": 1,
        "name": "demo-project",
        "description": "demo description",
        "createdAt": "2026-04-15T10:00:00",
        "status": "active",
        "protocolsCount": 7,
        "statusCounts": None,
        "diskUsage": "3.00 GB",
        "isOwner": True,
        "isShared": False,
        "permission": "owner",
        "projectOwnerId": 1,
        "updatedAt": "2026-04-15T11:00:00",
        "thumbnailUrl": "/projects/1/thumbnail",
        "thumbnailRebuildUrl": "/projects/1/thumbnail/rebuild",
        "thumbnailItemsUrl": "/projects/1/thumbnail-items",
        "thumbnailVersion": "1:2026-04-15T11:00:00:7:postgresql",
    }

    assert service.currentProject is None


def test_GetProjectSummaryFromPostgresqlReturnsNoneWhenProjectIsNotAccessible(
    service,
    mapper,
    currentUser,
):
    result = service.getProjectSummaryFromPostgresql(
        mapper=mapper,
        projectId=999,
        currentUser=currentUser,
    )

    assert result is None
    assert mapper.lastGetProjectCall == {
        "projectId": 999,
        "userId": 1,
    }


def test_GetProjectSummaryFromPostgresqlKeepsSharedProjectFlags(
    service,
    mapper,
    currentUser,
    monkeypatch,
):
    mapper.projectsById[(2, 1)] = {
        "id": 2,
        "name": "/some/scipion/projects/shared-project",
        "description": "shared description",
        "createdAt": "2026-04-15T10:00:00",
        "updatedAt": "2026-04-15T11:00:00",
        "status": "active",
        "ownerId": 99,
        "isOwner": False,
        "isShared": True,
        "permission": "read",
    }

    mapper.projectProtocolCounts[2] = 4
    monkeypatch.setattr(service, "getProjectSize", lambda path: 0)

    result = service.getProjectSummaryFromPostgresql(
        mapper=mapper,
        projectId=2,
        currentUser=currentUser,
    )

    assert result["name"] == "shared-project"
    assert result["protocolsCount"] == 4
    assert result["isOwner"] is False
    assert result["isShared"] is True
    assert result["permission"] == "read"
    assert result["projectOwnerId"] == 99
    assert result["thumbnailVersion"] == "2:2026-04-15T11:00:00:4:postgresql"


def test_BuildProtocolsGraphCanRunWithoutRuntimeFallback(
        service,
        monkeypatch,
):
    def failRuntimeLookup(protocolId):
        raise AssertionError("buildProtocolsGraph should not use runtime fallback")

    service._tryGetScipionProtocolByRuntimeId = failRuntimeLookup

    class FakeImportMovies:
        @classmethod
        def getClassLabel(cls):
            return "pwem - import movies"

    monkeypatch.setattr(
        ScipionClassHierarchyResolver,
        "loadScipionProtocolClasses",
        lambda: {
            "ProtImportMovies": FakeImportMovies,
        },
    )

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "10",
                "protocolClassName": "ProtImportMovies",
                "status": "finished",
                "createdAt": "2026-09-01T09:00:00+00:00",
                "updatedAt": "2026-09-03T08:30:00+00:00",
            },
        ],
        tags={
            "10": ["import"],
        },
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={
            "10": {
                "outputMovies": {
                    "mapperKind": "flat_set",
                    "className": "SetOfMovies",
                    "itemsCount": 25,
                },
            },
        },
        workingDirSizeByProtocolId={"10": 2147483648},
        allowRuntimeFallback=False,
    )

    assert graph["PROJECT"]["children"] == ["10"]

    assert graph["10"]["protocolId"] == "10"
    assert graph["10"]["label"] == "pwem - import movies"
    assert graph["10"]["status"] == "finished"
    assert graph["10"]["tags"] == ["import"]
    assert graph["10"]["extraTableColumns"] == {
        "updatedAt": {
            "label": "Updated",
            "value": "2026-09-03T08:30:00+00:00",
            "type": "datetime",
            "defaultVisible": True,
        },
        "createdAt": {
            "label": "Created",
            "value": "2026-09-01T09:00:00+00:00",
            "type": "datetime",
            "defaultVisible": False,
        },
        "workingDirSize": {
            "label": "Working dir",
            "value": 2147483648,
            "type": "bytes",
            "defaultVisible": True,
        },
    }


    assert graph["10"]["outputs"] == [
        {
            "name": "outputMovies",
            "paramClass": "PointerParam",
            "pointerClass": "SetOfMovies",
            "pointerClassHierarchy": [
                "SetOfMovies",
                "SetOfMicrographsBase",
                "SetOfImages",
                "EMSet",
                "Set",
                "EMObject",
                "Object",
            ],
            "info": "",
            "value": "10.outputMovies",
            "parentId": "10",
            "persisted": True,
            "persistence": {
                "mapperKind": "flat_set",
                "className": "SetOfMovies",
                "itemsCount": 25,
            },
        },
    ]


def test_BuildProtocolsGraphUsesPostgresqlDependenciesWithoutRuntime(service):
    service._tryGetScipionProtocolByRuntimeId = lambda protocolId: (_ for _ in ()).throw(
        AssertionError("buildProtocolsGraph should not use runtime fallback")
    )

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "10",
                "protocolClassName": "ProtImportMovies",
                "status": "finished",
            },
            {
                "protocolId": "20",
                "protocolClassName": "ProtMotionCorr",
                "status": "running",
            },
        ],
        tags={},
        dependencyMap={
            "10": {
                "parents": [],
                "children": ["20"],
            },
            "20": {
                "parents": ["10"],
                "children": [],
            },
        },
        runMap={},
        persistedOutputsByProtocolId={},
        allowRuntimeFallback=False,
    )

    assert graph["PROJECT"]["children"] == ["10"]

    assert graph["10"]["children"] == ["20"]
    assert graph["10"]["parents"] == []

    assert graph["20"]["children"] == []
    assert graph["20"]["parents"] == ["10"]


def test_LoadProjectFromPostgresqlBuildsWorkflowTreeWithoutRuntime(
    service,
    mapper,
    monkeypatch,
    tmp_path,
):
    projectPath = tmp_path / "demo-project"
    projectPath.mkdir(parents=True, exist_ok=True)

    class FakeImportMovies:
        @classmethod
        def getClassLabel(cls):
            return "pwem - import movies"

    class FakeMotionCorr:
        @classmethod
        def getClassLabel(cls):
            return "motioncorr - movie alignment"

    monkeypatch.setattr(
        ScipionClassHierarchyResolver,
        "loadScipionProtocolClasses",
        lambda: {
            "ProtImportMovies": FakeImportMovies,
            "ProtMotionCorr": FakeMotionCorr,
        },
    )

    dbProj = {
        "id": 1,
        "name": str(projectPath),
        "createdAt": "2026-04-15T10:00:00",
        "updatedAt": "2026-04-15T11:00:00",
        "status": "active",
        "ownerId": 1,
    }

    pgGraphData = {
        "tags": {
            "10": ["import"],
        },
        "dependencyMap": {
            "10": {
                "parents": [],
                "children": ["20"],
            },
            "20": {
                "parents": ["10"],
                "children": [],
            },
        },
        "protocolRows": [
            {
                "protocolId": "10",
                "protocolClassName": "ProtImportMovies",
                "status": "finished",
            },
            {
                "protocolId": "20",
                "protocolClassName": "ProtMotionCorr",
                "status": "running",
            },
        ],
        "persistedOutputsByProtocolId": {
            "10": {
                "outputMovies": {
                    "className": "SetOfMovies",
                    "itemsCount": 25,
                },
            },
        },
    }

    monkeypatch.setattr(
        service,
        "_loadProjectGraphDataFromPostgresql",
        lambda mapper, projectId: pgGraphData,
    )

    def failRuntime(*args, **kwargs):
        raise AssertionError("loadProjectFromPostgresql should not touch Scipion runtime")

    import app.backend.api.services.project_service as project_service_module
    monkeypatch.setattr(project_service_module, "ScipionProject", failRuntime)

    result = service.loadProjectFromPostgresql(
        dbProj=dbProj,
        mapper=mapper,
    )

    assert result["id"] == 1
    assert result["name"] == str(projectPath)
    assert result["shortName"] == "demo-project"
    assert result["createdAt"] == "2026-04-15T10:00:00"
    assert result["status"] == "active"
    assert result["path"] == projectPath
    assert result["thumbnailUrl"] == "/projects/1/thumbnail"
    assert result["thumbnailRebuildUrl"] == "/projects/1/thumbnail/rebuild"
    assert result["thumbnailItemsUrl"] == "/projects/1/thumbnail-items"

    graph = result["protocols"]

    assert graph["PROJECT"]["children"] == ["10"]

    assert graph["10"]["protocolId"] == "10"
    assert graph["10"]["children"] == ["20"]
    assert graph["10"]["parents"] == []
    assert graph["10"]["label"] == "pwem - import movies"
    assert graph["10"]["status"] == "finished"
    assert graph["10"]["tags"] == ["import"]
    assert graph["10"]["outputs"][0]["name"] == "outputMovies"
    assert graph["10"]["outputs"][0]["persisted"] is True

    assert graph["20"]["protocolId"] == "20"
    assert graph["20"]["children"] == []
    assert graph["20"]["parents"] == ["10"]
    assert graph["20"]["label"] == "motioncorr - movie alignment"
    assert graph["20"]["status"] == "running"


def test_GetProjectByIdLoadsWorkflowFromPostgresql(
    service,
    mapper,
    currentUser,
    monkeypatch,
    tmp_path,
):
    projectPath = tmp_path / "demo-project"
    projectPath.mkdir(parents=True, exist_ok=True)

    mapper.projectsById[(1, 1)] = {
        "id": 1,
        "name": str(projectPath),
        "description": "demo description",
        "createdAt": "2026-04-15T10:00:00",
        "updatedAt": "2026-04-15T11:00:00",
        "status": "active",
        "ownerId": 1,
        "isOwner": True,
        "isShared": False,
        "permission": "owner",
    }

    def failRuntimeLoad(*args, **kwargs):
        raise AssertionError(
            "getProjectById should not create a runtime project"
        )

    capturedPgLoad = {}

    def fakeLoadProjectFromPostgresql(dbProj, mapper):
        capturedPgLoad["dbProj"] = dbProj
        capturedPgLoad["mapper"] = mapper
        return {
            "id": dbProj["id"],
            "name": dbProj["name"],
            "shortName": "demo-project",
            "createdAt": str(dbProj["createdAt"]),
            "status": str(dbProj["status"]),
            "path": projectPath,
            "protocols": {
                "PROJECT": {
                    "protocolId": "PROJECT",
                    "children": [],
                },
            },
        }

    monkeypatch.setattr(
        service,
        "_loadPostgresqlRuntimeProject",
        failRuntimeLoad,
    )
    monkeypatch.setattr(service, "loadProjectFromPostgresql", fakeLoadProjectFromPostgresql)

    result = service.getProjectById(
        mapper=mapper,
        projectId=1,
        currentUser=currentUser,
    )

    assert result["id"] == 1
    assert result["protocols"]["PROJECT"]["protocolId"] == "PROJECT"
    assert capturedPgLoad["dbProj"]["id"] == 1
    assert capturedPgLoad["mapper"] is mapper


def test_LoadProjectGraphDataFromPostgresqlUsesPersistedOutputSummariesLoader(
        service,
        mapper,
        monkeypatch,
):
    mapper.getProjectProtocolTagIdsByProtocolId = (
        lambda projectId: {}
    )

    mapper.getProjectProtocolAdjacencyMap = (
        lambda projectId: {}
    )

    mapper.getProtocols = (
        lambda projectId: []
    )

    called = {}

    def fakeLoadPersistedOutputSummaries(
            mapperArg,
            projectIdArg,
    ):
        called["mapper"] = mapperArg
        called["projectId"] = (
            projectIdArg
        )

        return {
            "10": {
                "outputMovies": {
                    "className": (
                        "SetOfMovies"
                    ),
                    "itemsCount": 25,
                },
            },
        }

    monkeypatch.setattr(
        service,
        (
            "_loadPersistedOutput"
            "SummariesByProtocolId"
        ),
        fakeLoadPersistedOutputSummaries,
    )

    result = (
        service
        ._loadProjectGraphDataFromPostgresql(
            mapper=mapper,
            projectId=1,
        )
    )

    assert called == {
        "mapper": mapper,
        "projectId": 1,
    }

    assert (
        result[
            "persistedOutputsByProtocolId"
        ]
        == {
            "10": {
                "outputMovies": {
                    "className": (
                        "SetOfMovies"
                    ),
                    "itemsCount": 25,
                },
            },
        }
    )


def test_BuildProtocolsGraphUsesPersistedOutputInfoWithoutRuntime(service):
    def failRuntimeLookup(protocolId):
        raise AssertionError("buildProtocolsGraph should not use runtime fallback")

    service._tryGetScipionProtocolByRuntimeId = failRuntimeLookup

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "2",
                "protocolClassName": "ProtRelionExtractParticles",
                "status": "finished",
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={
            "2": {
                "outputParticles": {
                    "mapperKind": "flat_set",
                    "className": "SetOfParticles",
                    "itemsCount": 372,
                    "info": "Particles (372 items, 140x140, 4.00 A/px)",
                },
            },
        },
        allowRuntimeFallback=False,
    )

    assert graph["2"]["outputs"] == [
        {
            "name": "outputParticles",
            "paramClass": "PointerParam",
            "pointerClass": "SetOfParticles",
            "pointerClassHierarchy": [
                "SetOfParticles",
                "SetOfImages",
                "EMSet",
                "Set",
                "EMObject",
                "Object",
            ],
            "info": "Particles (372 items, 140x140, 4.00 A/px)",
            "value": "2.outputParticles",
            "parentId": "2",
            "persisted": True,
            "persistence": {
                "mapperKind": "flat_set",
                "className": "SetOfParticles",
                "itemsCount": 372,
                "info": "Particles (372 items, 140x140, 4.00 A/px)",
            },
        },
    ]


def test_GetProtocolWorkingDirSizesCalculatesSizesInBatch(service, tmp_path, monkeypatch):
    projectPath = tmp_path / "project"
    runsPath = projectPath / "Runs"
    firstWorkingDir = runsPath / "000010_ProtImportMovies"
    secondWorkingDir = runsPath / "000020_ProtMotionCorr"

    firstWorkingDir.mkdir(parents=True)
    secondWorkingDir.mkdir(parents=True)

    calls = []

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fakeRun(command, capture_output, text, check):
        calls.append(command)
        paths = command[2:]
        values = {
            str(firstWorkingDir): 1024,
            str(secondWorkingDir): 2147483648,
        }
        return Result("\n".join(f"{values[path]}\t{path}" for path in paths))

    monkeypatch.setattr("app.backend.api.services.project_service.subprocess.run", fakeRun)

    sizes = service.getProtocolWorkingDirSizes(
        projectPath,
        [
            {"protocolId": "10", "protocolClassName": "ProtImportMovies"},
            {"protocolId": "20", "protocolClassName": "ProtMotionCorr"},
        ],
    )

    assert sizes == {
        "10": 1024,
        "20": 2147483648,
    }

    assert len(calls) == 1
    assert calls[0][0:2] == ["du", "-sb"]


def test_BuildProtocolsGraphPreservesPersistedOutputClassHierarchy(
        service,
):
    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "10",
                "protocolClassName": "ProtImportMovies",
                "status": "finished",
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={
            "10": {
                "outputMicrographs": {
                    "className": "SetOfMicrographs",
                },
            },
        },
        allowRuntimeFallback=False,
    )

    output = graph[
        "10"
    ][
        "outputs"
    ][0]

    assert (
        output["pointerClass"]
        == "SetOfMicrographs"
    )

    assert (
        "SetOfImages"
        in output[
            "pointerClassHierarchy"
        ]
    )


def test_GetProtocolRuntimeSummariesPreservesOutputClassHierarchy(
        service,
        mapper,
        projectServiceModule,
        monkeypatch,
):
    mapper.getProjectProtocolRuntimeRows = (
        lambda projectId, protocolIds: [
            {
                "protocolId": "10",
                "status": "running",
                "params": {},
            },
        ]
    )

    mapper.getProjectProtocolStepSummaryByProtocolId = (
        lambda projectId, protocolIds=None: {}
    )

    class RuntimeOutputPersistenceStub:
        def loadPersistedOutputSummariesByProtocolId(
                self,
                mapper,
                projectId,
                protocolIds=None,
        ):
            return {
                "10": {
                    "outputMicrographs": {
                        "className":
                            "SetOfMicrographs",
                    },
                },
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolOutputPersistenceService",
        RuntimeOutputPersistenceStub,
    )

    summaries = (
        service
        .getProtocolRuntimeSummaries(
            mapper=mapper,
            projectId=1,
            protocolIds=[10],
        )
    )

    output = summaries[
        0
    ][
        "outputs"
    ][0]

    assert (
        output["pointerClass"]
        == "SetOfMicrographs"
    )

    assert (
        "SetOfImages"
        in output[
            "pointerClassHierarchy"
        ]
    )


def test_GetProtocolRuntimeSummariesWorksForProtocolWithoutOutputsYet(
        service,
        mapper,
        projectServiceModule,
        monkeypatch,
):
    mapper.getProjectProtocolRuntimeRows = (
        lambda projectId, protocolIds: [
            {
                "protocolId": "10",
                "status": "running",
                "params": {},
            },
        ]
    )

    mapper.getProjectProtocolStepSummaryByProtocolId = (
        lambda projectId, protocolIds=None: {}
    )

    class RuntimeOutputPersistenceStub:
        def loadPersistedOutputSummariesByProtocolId(
                self,
                mapper,
                projectId,
                protocolIds=None,
        ):
            return {}

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolOutputPersistenceService",
        RuntimeOutputPersistenceStub,
    )

    summaries = (
        service
        .getProtocolRuntimeSummaries(
            mapper=mapper,
            projectId=1,
            protocolIds=[10],
        )
    )

    assert summaries[0]["status"] == "running"
    assert summaries[0]["outputs"] == []

def test_BuildProtocolsGraphExposesProtocolClassHierarchyForPointers(
        service,
        projectServiceModule,
        monkeypatch,
):
    monkeypatch.setattr(
        projectServiceModule.ScipionClassHierarchyResolver,
        "getPersistedProtocolClassHierarchy",
        lambda protocolClassName: [
            protocolClassName,
            "ProtProcessParticles",
            "EMProtocol",
            "Protocol",
            "Object",
        ],
        raising=False,
    )

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "21",
                "protocolClassName": (
                    "XmippProtShiftParticles"
                ),
                "status": "finished",
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={},
        allowRuntimeFallback=False,
    )

    protocol = graph["21"]

    assert (
        protocol["protocolClassName"]
        == "XmippProtShiftParticles"
    )

    assert protocol[
        "protocolClassHierarchy"
    ] == [
        "XmippProtShiftParticles",
        "ProtProcessParticles",
        "EMProtocol",
        "Protocol",
        "Object",
    ]

def test_BuildProtocolsGraphPreservesRuntimeDirectProtocolPointer(
        service,
):
    class ParentProtocolStub:
        def getObjId(self):
            return 21

        def getClassName(self):
            return "XmippProtShiftParticles"

        def __str__(self):
            return "Shift particles"

    class DirectProtocolPointerStub:
        def __init__(self, parentProtocol):
            self.parentProtocol = (
                parentProtocol
            )

        def get(self):
            return self.parentProtocol

        def getObjValue(self):
            return self.parentProtocol

        def getExtended(self):
            return None

    class ChildProtocolStub:
        runName = None
        numberOfSteps = 0
        stepsDone = 0

        def __init__(self):
            parentProtocol = (
                ParentProtocolStub()
            )

            self.inputProtocol = (
                DirectProtocolPointerStub(
                    parentProtocol
                )
            )

        def __str__(self):
            return "Shift volume"

        def getObjId(self):
            return 22

        def getStatus(self):
            return "saved"

        def isInteractive(self):
            return False

        def iterInputAttributes(self):
            return [
                (
                    "inputProtocol",
                    self.inputProtocol,
                ),
            ]

        def iterOutputAttributes(self):
            return []

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "22",
                "protocolClassName": (
                    "XmippProtShiftVolume"
                ),
                "status": "saved",
            },
        ],
        tags={},
        dependencyMap={},
        runMap={
            "22": ChildProtocolStub(),
        },
        persistedOutputsByProtocolId={},
        allowRuntimeFallback=False,
    )

    assert len(
        graph["22"]["inputs"]
    ) == 1

    inputItem = (
        graph["22"]["inputs"][0]
    )

    assert inputItem[
        "name"
    ] == "inputProtocol"

    assert inputItem[
        "parentId"
    ] == 21

    assert inputItem[
        "value"
    ] == "21"

def test_BuildProtocolsGraphKeepsPersistedLabelSeparateFromRunName(
        service,
):
    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "2",
                "protocolClassName": "ProtImportMovies",
                "status": "saved",
                "params": {
                    "object.label": "pwem - import movies",
                    "runName": "leon",
                },
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={},
        allowRuntimeFallback=False,
    )

    assert graph["2"]["label"] == "pwem - import movies"
    assert graph["2"]["runName"] == "leon"

def test_BuildProtocolsGraphUsesClassLabelInsteadOfLegacyNumberedObjectLabel(
        service,
        monkeypatch,
):
    class FakeProtocolClass:
        @classmethod
        def getClassLabel(cls):
            return "motioncorr - movie alignment"

    monkeypatch.setattr(
        ScipionClassHierarchyResolver,
        "loadScipionProtocolClasses",
        lambda: {
            "ProtMotionCorr": FakeProtocolClass,
        },
    )

    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "27",
                "protocolClassName": "ProtMotionCorr",
                "status": "saved",
                "params": {
                    "object.label": "motioncorr - movie alignment (27)",
                    "runName": "motioncorr - movie alignment",
                },
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={},
        allowRuntimeFallback=False,
    )

    assert graph["27"]["label"] == "motioncorr - movie alignment"
    assert graph["27"]["runName"] == "motioncorr - movie alignment"


# 45 RED: generic nested pointer item compatibility contract
# The form selector consumes GRAPH outputs (including lightweight updates),
# not only ProtocolFormSerializer's individual protocol context.


def test_NestedPointerItemContractGraphPreservesPersistedItemHierarchy(service):
    graph = service.buildProtocolsGraph(
        projectId=1,
        protocolRows=[
            {
                "protocolId": "10",
                "protocolClassName": "ProtImportVolumes",
                "status": "finished",
            },
        ],
        tags={},
        dependencyMap={},
        runMap={},
        persistedOutputsByProtocolId={
            "10": {
                "outputVolumes": {
                    "className": "SetOfVolumes",
                    "itemClassName": "Volume",
                },
            },
        },
        allowRuntimeFallback=False,
    )

    output = graph["10"]["outputs"][0]
    assert output["pointerClass"] == "SetOfVolumes"
    assert output["pointerClassHierarchy"][0] == "SetOfVolumes"
    assert "Volume" not in output["pointerClassHierarchy"]
    assert output["itemClassName"] == "Volume"
    assert output["itemClassHierarchy"][0] == "Volume"


def test_NestedPointerItemContractLightweightUpdatesKeepItemHierarchy(
        service, mapper, projectServiceModule, monkeypatch,
):
    mapper.getProjectProtocolRuntimeRows = (
        lambda projectId, protocolIds: [
            {"protocolId": "10", "status": "running", "params": {}},
        ]
    )
    mapper.getProjectProtocolStepSummaryByProtocolId = lambda projectId, protocolIds=None: {}

    class RuntimeOutputPersistenceStub:
        def loadPersistedOutputSummariesByProtocolId(self, mapper, projectId, protocolIds=None):
            return {
                "10": {
                    "outputParticles": {
                        "className": "SetOfParticles",
                        "itemClassName": "Particle",
                    },
                },
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolOutputPersistenceService",
        RuntimeOutputPersistenceStub,
    )

    summaries = service.getProtocolRuntimeSummaries(
        mapper=mapper,
        projectId=1,
        protocolIds=[10],
    )
    output = summaries[0]["outputs"][0]
    assert output["pointerClass"] == "SetOfParticles"
    assert output["pointerClassHierarchy"][0] == "SetOfParticles"
    assert "Particle" not in output["pointerClassHierarchy"]
    assert output["itemClassName"] == "Particle"
    assert output["itemClassHierarchy"][0] == "Particle"
