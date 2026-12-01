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
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict

logger = logging.getLogger(__name__)


class RuntimeProjectImportService:
    """Orchestrate project import with PostgreSQL and filesystem rollback."""

    def importProject(
            self,
            *,
            mapper,
            ownerId: int,
            sourcePath: Path,
            targetPath: Path,
            projectsPath: Path,
            description: str,
            statusValue: str,
            migrateProjectCallback: Callable[
                [int, str],
                Dict[str, Any],
            ],
            progress=None,
    ) -> Dict[str, Any]:
        """progress: an ImportProgress told how the copy goes (None: nobody waits for it)."""
        sourcePath = Path(sourcePath).expanduser().resolve(strict=True)
        targetPath = Path(targetPath).expanduser()
        projectsPath = Path(projectsPath).expanduser().resolve(strict=True)

        self._validateTargetPath(
            targetPath=targetPath,
            projectsPath=projectsPath,
        )

        dbProjectId = None

        try:
            self._materializeProject(
                sourcePath=sourcePath,
                targetPath=targetPath,
                progress=progress,
            )

            dbProjectId = mapper.insertProject(
                ownerId=ownerId,
                name=str(targetPath),
                description=description,
                status=statusValue,
            )

            migrationReport = migrateProjectCallback(
                int(dbProjectId),
                str(targetPath),
            )

            dbProject = mapper.getProject(
                projectId=int(dbProjectId),
                userId=ownerId,
            )

            if not dbProject:
                raise RuntimeError(
                    "Imported project could not be read from PostgreSQL"
                )

            return {
                "projectId": int(dbProjectId),
                "project": dbProject,
                "migration": migrationReport,
                "projectPath": str(targetPath),
                "materialization": "managed-copy",
            }

        except Exception as error:
            rollbackErrors = []
            canRemoveTarget = dbProjectId is None

            if dbProjectId is not None:
                try:
                    deleted = mapper.deleteProject(
                        int(dbProjectId),
                        ownerId,
                    )

                    if deleted:
                        canRemoveTarget = True
                    else:
                        remainingProject = mapper.getProject(
                            projectId=int(dbProjectId),
                            userId=ownerId,
                        )

                        if remainingProject:
                            rollbackErrors.append(
                                "PostgreSQL rollback did not delete project %s"
                                % dbProjectId
                            )
                        else:
                            canRemoveTarget = True

                except Exception as rollbackError:
                    rollbackErrors.append(
                        "PostgreSQL rollback failed: %s"
                        % rollbackError
                    )

            if canRemoveTarget:
                try:
                    self._removeTargetPath(targetPath)
                except Exception as rollbackError:
                    rollbackErrors.append(
                        "Filesystem rollback failed: %s"
                        % rollbackError
                    )
            else:
                rollbackErrors.append(
                    "Filesystem rollback was skipped because "
                    "the PostgreSQL project row still exists"
                )

            from app.backend.api.services.import_progress import ImportStopped

            if self._isStop(error):
                # The user stopped it: undone, and said so as a stop, not a failure
                if rollbackErrors:
                    logger.warning("Undoing a stopped import left: %s", "; ".join(rollbackErrors))
                raise ImportStopped("The import was stopped") from error

            detail = "Project import failed: %s" % error

            if rollbackErrors:
                detail += ". " + "; ".join(rollbackErrors)

            raise RuntimeError(detail) from error

    @staticmethod
    def _isStop(error: BaseException) -> bool:
        """Whether the error is (or comes from) the user stopping the import: reading the protocols may wrap it."""
        from app.backend.api.services.import_progress import ImportStopped

        seen = 0
        while error is not None and seen < 10:
            if isinstance(error, ImportStopped):
                return True
            error = error.__cause__ or error.__context__
            seen += 1
        return False

    @staticmethod
    def _validateTargetPath(
            *,
            targetPath: Path,
            projectsPath: Path,
    ) -> None:
        targetParent = targetPath.parent.resolve(strict=False)

        if targetParent != projectsPath:
            raise RuntimeError(
                "Import target must be a direct child of PROJECTS_PATH: %s"
                % targetPath
            )

        if os.path.lexists(targetPath):
            raise RuntimeError(
                "Import target already exists: %s"
                % targetPath
            )

    @classmethod
    def _materializeProject(
            cls,
            *,
            sourcePath: Path,
            targetPath: Path,
            progress=None,
    ) -> None:
        targetPath.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        copyFunction = shutil.copy2
        if progress is not None:
            from app.backend.api.services.import_progress import treeSize

            progress.step("counting")
            size = treeSize(str(sourcePath))
            progress.step("copying", total=size["bytes"], unit="bytes")
            progress.state["files"] = size["files"]

            def copyFunction(source, target, *args, **kwargs):
                progress.checkStop()
                result = shutil.copy2(source, target, *args, **kwargs)
                try:
                    if not os.path.islink(source):
                        progress.advance(os.lstat(source).st_size)
                except OSError:
                    pass
                return result

        shutil.copytree(
            str(sourcePath),
            str(targetPath),
            symlinks=True,
            copy_function=copyFunction,
        )

        cls._rebaseCopiedRelativeSymlinks(
            sourcePath=sourcePath,
            targetPath=targetPath,
        )

    @staticmethod
    def _rebaseCopiedRelativeSymlinks(
            *,
            sourcePath: Path,
            targetPath: Path,
    ) -> None:
        sourcePath = Path(sourcePath).resolve()
        targetPath = Path(targetPath).resolve()

        for root, dirNames, fileNames in os.walk(
                sourcePath,
                followlinks=False,
        ):
            rootPath = Path(root)

            for name in list(dirNames) + list(fileNames):
                sourceLink = rootPath / name

                if not sourceLink.is_symlink():
                    continue

                rawTarget = Path(
                    os.readlink(sourceLink)
                )

                # Absolute symlinks are location-independent.
                if rawTarget.is_absolute():
                    continue

                relativeLinkPath = sourceLink.relative_to(
                    sourcePath
                )

                targetLink = (
                        targetPath
                        / relativeLinkPath
                )

                sourceTarget = (
                        sourceLink.parent
                        / rawTarget
                ).resolve(strict=False)

                try:
                    internalTarget = sourceTarget.relative_to(
                        sourcePath
                    )

                    desiredTarget = (
                            targetPath
                            / internalTarget
                    )

                except ValueError:
                    # External target: keep pointing to the same
                    # filesystem location as the original project.
                    desiredTarget = sourceTarget

                rebasedTarget = os.path.relpath(
                    str(desiredTarget),
                    start=str(targetLink.parent),
                )

                targetLink.unlink()

                os.symlink(
                    rebasedTarget,
                    targetLink,
                )


    @staticmethod
    def _removeTargetPath(targetPath: Path) -> None:
        if not os.path.lexists(targetPath):
            return

        if targetPath.is_symlink():
            targetPath.unlink()
            return

        if targetPath.is_dir():
            # Moved aside at once and removed in the background, as a deleted project is: a big copy does not
            # keep the request waiting
            from app.backend.utils.background_delete import deleteInBackground

            deleteInBackground(targetPath)
            return

        targetPath.unlink()
