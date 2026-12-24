"""Workspace Profile configuration service."""

from __future__ import annotations

from dataclasses import dataclass

from morrow.application.configuration import (
    ConfigurationChangeResult,
    ConfigurationChangeStatus,
    ConfigurationCommand,
    PreparedConfigurationChange,
    ProfileSaveResult,
    ProfileSaveStatus,
    configuration_state_digest,
    render_configuration_preview,
    validate_profile_candidate,
)
from morrow.core.domain import canonical_json_bytes, refuse_secret_material
from morrow.core.models import Profile, StateLoadStatus, StatePresence, StateWriteStatus


class ConfigurationValidationError(ValueError):
    """The typed configuration command is invalid for Profile."""


class ConfigurationReadOnlyError(RuntimeError):
    """The Profile document is corrupt, future-versioned, or read-only."""


class ConfigurationNotFoundError(ValueError):
    """A required Profile document does not exist."""


class ConfigurationConflictError(RuntimeError):
    """The Profile document changed after the command was prepared."""


class ConfigurationStateError(RuntimeError):
    """The Profile store rejected an otherwise valid write."""


class ProfilePublicationError(ConfigurationStateError):
    """The replacement may already be visible even though sync failed."""

    def __init__(self, revision: int | None):
        self.revision = revision
        self.publication = (
            "published_durability_unconfirmed"
            if revision is not None
            else "publication_unconfirmed"
        )
        super().__init__(
            f"画像第 {revision} 版已可见，但持久化未确认，请重新加载核对。"
            if revision is not None
            else "画像发布结果未确认，请重新加载核对。"
        )


class ConfigPatchService:
    """Prepare and apply optimistic single-field Profile changes."""

    def __init__(self, project_store, workspace_id: str, session=None) -> None:
        self.project_store = project_store
        self.workspace_id = workspace_id
        self.session = session

    @dataclass(frozen=True)
    class _State:
        profile: Profile | None
        revision: int
        presence: StatePresence

    @staticmethod
    def _command(command: ConfigurationCommand) -> ConfigurationCommand:
        if isinstance(command, ConfigurationCommand):
            return command
        try:
            return ConfigurationCommand.model_validate(command, strict=True)
        except ValueError as exc:
            raise ConfigurationValidationError(str(exc)) from None

    def _state_for(self, scope: str, target: str) -> _State:
        if scope != "workspace" or target != "profile":
            raise ConfigurationValidationError("配置服务只支持 workspace Profile")
        if self.session is not None and self.session.read_only:
            raise ConfigurationReadOnlyError("当前工作空间状态版本较新，只允许独立只读对话")
        current = self.project_store.load_profile(self.workspace_id)
        if current.status is not StateLoadStatus.OK:
            raise ConfigurationReadOnlyError("Profile 不可安全加载，已禁止覆盖")
        return self._State(
            current.value.profile if current.value is not None else None,
            current.revision or 0,
            current.presence,
        )

    def _sync_session(self, state):
        if self.session is not None:
            self.session.profile = state.profile
            self.session.profile_revision = state.revision
            self.session.profile_presence = state.presence

    def _check_write(self, written):
        if written.status is StateWriteStatus.REVISION_CONFLICT:
            raise ConfigurationConflictError("配置版本已变化，请重试")
        if written.status is StateWriteStatus.OK:
            return
        if written.error in {"published_durability_unconfirmed", "publication_unconfirmed"}:
            if self.session is not None:
                try:
                    self._sync_session(self._state_for("workspace", "profile"))
                except ConfigurationReadOnlyError:
                    self.session.read_only = True
            raise ProfilePublicationError(written.revision)
        raise ConfigurationStateError("配置写入失败")

    def _state(self, command: ConfigurationCommand) -> _State:
        return self._state_for(command.scope, command.target)

    @staticmethod
    def _normalize(value: object) -> str:
        return " ".join(str(value).split()).casefold()

    @classmethod
    def _candidate(cls, command: ConfigurationCommand, base: Profile) -> tuple[Profile, bool]:
        data = base.model_copy(deep=True)
        if command.path is None:
            raise ConfigurationValidationError("此操作需要 path")
        try:
            if command.operation == "set":
                setattr(data, command.path, command.value)
            elif command.operation == "unset":
                setattr(data, command.path, None)
            elif command.operation in {"append", "remove"}:
                if not isinstance(command.value, str):
                    raise ConfigurationValidationError("列表操作的 value 必须是字符串")
                values = list(getattr(data, command.path))
                matches = [
                    item for item in values if cls._normalize(item) == cls._normalize(command.value)
                ]
                if command.operation == "append":
                    if matches:
                        return base, False
                    values.append(command.value)
                elif not matches:
                    return base, False
                elif len(matches) > 1:
                    raise ConfigurationValidationError("删除目标必须精确匹配一个值")
                else:
                    values.remove(matches[0])
                setattr(data, command.path, values)
            else:
                raise ConfigurationValidationError("不支持的 Profile 操作")
            candidate = Profile.model_validate(data)
        except ConfigurationValidationError:
            raise
        except ValueError as exc:
            raise ConfigurationValidationError("配置值不符合字段类型或约束") from exc
        return candidate, candidate != base

    @classmethod
    def _inverse(
        cls, command: ConfigurationCommand, base: Profile | None
    ) -> ConfigurationCommand | None:
        if base is None or command.path is None or command.operation == "reset":
            return None
        if command.operation == "append":
            return command.model_copy(update={"operation": "remove"})
        if command.operation == "remove":
            matches = [
                item
                for item in getattr(base, command.path)
                if cls._normalize(item) == cls._normalize(command.value)
            ]
            return (
                command.model_copy(update={"operation": "append", "value": matches[0]})
                if len(matches) == 1
                else None
            )
        old_value = getattr(base, command.path)
        if command.operation == "unset":
            return (
                command.model_copy(update={"operation": "set", "value": old_value})
                if old_value is not None
                else None
            )
        if old_value is None:
            return (
                None
                if command.path == "name"
                else command.model_copy(update={"operation": "unset", "value": None})
            )
        return command.model_copy(update={"operation": "set", "value": old_value})

    def prepare(self, command: ConfigurationCommand) -> PreparedConfigurationChange:
        command = self._command(command)
        state = self._state(command)
        if command.operation == "reset":
            candidate = None
            changed = state.presence is StatePresence.PRESENT
            after_presence = StatePresence.CLEARED
        elif state.profile is None:
            if command.operation != "set" or command.path != "name":
                raise ConfigurationNotFoundError("Profile 尚未创建")
            try:
                candidate = Profile(name=command.value)
            except ValueError as exc:
                raise ConfigurationValidationError("配置值不符合字段类型或约束") from exc
            changed = True
            after_presence = StatePresence.PRESENT
        else:
            candidate, changed = self._candidate(command, state.profile)
            after_presence = StatePresence.PRESENT if changed else state.presence
        before_digest = configuration_state_digest(state.presence, state.profile)
        after_digest = configuration_state_digest(after_presence, candidate)
        return PreparedConfigurationChange(
            command=command,
            expected_revision=state.revision,
            before_presence=state.presence,
            before_digest=before_digest,
            after_digest=after_digest,
            expected_applied_revision=state.revision + 1 if changed else None,
            inverse_command=self._inverse(command, state.profile),
            changed=changed,
            preview_lines=tuple(render_configuration_preview(command)),
        )

    @staticmethod
    def _result(
        command: ConfigurationCommand,
        status: ConfigurationChangeStatus,
        revision: int | None,
    ) -> ConfigurationChangeResult:
        return ConfigurationChangeResult(
            status=status,
            scope=command.scope,
            target=command.target,
            operation=command.operation,
            path=command.path,
            revision=revision,
        )

    def current_state(self, command: ConfigurationCommand) -> tuple[int, StatePresence, str]:
        state = self._state(self._command(command))
        return (
            state.revision,
            state.presence,
            configuration_state_digest(state.presence, state.profile),
        )

    def apply_prepared(
        self, prepared: PreparedConfigurationChange, *, operation_id: str
    ) -> ConfigurationChangeResult:
        if not operation_id.strip():
            raise ConfigurationValidationError("operation_id 不能为空")
        state = self._state(prepared.command)
        self._sync_session(state)
        current_digest = configuration_state_digest(state.presence, state.profile)
        if (
            prepared.changed
            and current_digest == prepared.after_digest
            and state.revision == prepared.expected_applied_revision
        ):
            return self._result(prepared.command, ConfigurationChangeStatus.APPLIED, state.revision)
        if state.revision != prepared.expected_revision or current_digest != prepared.before_digest:
            raise ConfigurationConflictError("配置版本或内容已变化，请重新预览")
        if not prepared.changed:
            return self._result(
                prepared.command, ConfigurationChangeStatus.UNCHANGED, state.revision
            )
        if prepared.command.operation == "reset":
            written = self.project_store.clear_profile(
                self.workspace_id, expected_revision=state.revision
            )
            candidate = None
            presence = StatePresence.CLEARED
        else:
            if state.profile is None:
                candidate = Profile(name=prepared.command.value)
            else:
                candidate, _ = self._candidate(prepared.command, state.profile)
            written = self.project_store.write_profile(
                self.workspace_id, candidate, expected_revision=state.revision
            )
            presence = StatePresence.PRESENT
        self._check_write(written)
        if self.session is not None:
            self.session.profile = candidate
            self.session.profile_revision = written.revision or 0
            self.session.profile_presence = presence
        return self._result(prepared.command, ConfigurationChangeStatus.APPLIED, written.revision)

    @staticmethod
    def _save_result(status: ProfileSaveStatus, revision: int) -> ProfileSaveResult:
        return ProfileSaveResult(
            status=status, scope="workspace", target="profile", revision=revision
        )

    @staticmethod
    def _refuse_profile_secrets(candidate: Profile) -> None:
        try:
            refuse_secret_material(
                canonical_json_bytes(candidate.model_dump(mode="json")),
                label="项目画像",
                profile="workflow_value_sensitive",
            )
        except ValueError:
            raise ConfigurationValidationError("项目画像不能包含凭据或密钥") from None

    def save_profile(
        self, candidate: Profile, *, expected_revision: int, operation_id: str
    ) -> ProfileSaveResult:
        """Publish one complete Profile snapshot through the existing file owner.

        A stale or advanced revision is an explicit conflict: this method never
        raises the caller expected_revision on its own and never publishes twice,
        so a retry after an interrupted receipt write cannot duplicate a revision.
        """
        if not operation_id.strip():
            raise ConfigurationValidationError("operation_id 不能为空")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
            raise ConfigurationValidationError("expected_revision 必须是非负整数")
        if expected_revision < 0:
            raise ConfigurationValidationError("expected_revision 必须是非负整数")
        state = self._state_for("workspace", "profile")
        self._sync_session(state)
        if state.revision != expected_revision:
            raise ConfigurationConflictError("Profile 版本已变化，请重新读取后再保存")
        try:
            validated = validate_profile_candidate(candidate)
        except ValueError as exc:
            raise ConfigurationValidationError(str(exc)) from None
        self._refuse_profile_secrets(validated)
        if state.presence is StatePresence.PRESENT and state.profile == validated:
            return self._save_result(ProfileSaveStatus.UNCHANGED, state.revision)
        written = self.project_store.write_profile(
            self.workspace_id, validated, expected_revision=state.revision
        )
        self._check_write(written)
        revision = written.revision or 0
        if self.session is not None:
            self.session.profile = validated
            self.session.profile_revision = revision
            self.session.profile_presence = StatePresence.PRESENT
        return self._save_result(ProfileSaveStatus.APPLIED, revision)

    def preflight(self, command: ConfigurationCommand) -> ConfigurationChangeResult:
        prepared = self.prepare(command)
        status = (
            ConfigurationChangeStatus.APPLIED
            if prepared.changed
            else ConfigurationChangeStatus.UNCHANGED
        )
        return self._result(prepared.command, status, prepared.expected_revision)

    def apply_command(self, command: ConfigurationCommand) -> ConfigurationChangeResult:
        prepared = self.prepare(command)
        return self.apply_prepared(prepared, operation_id=prepared.after_digest)
