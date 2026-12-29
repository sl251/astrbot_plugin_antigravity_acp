"""Use real ACP model ids/config options, never a hard-coded model list."""

from dataclasses import dataclass

from .config import EXPLICIT_THOUGHT_LEVELS, VALID_THOUGHT_LEVELS
from .errors import AgyError
from .transport import AcpClient


@dataclass(frozen=True)
class ModelSelection:
    model: str
    effort: str
    effective_effort: str
    default_level: str | None = None
    legacy: bool = False

    def matches_update(self, update: dict) -> bool:
        """Only ignore unambiguous echoes of the selected model and level."""
        if update.get("sessionUpdate") == "current_model_update":
            # set_model uses the exact catalog ID. A modern base ID alone
            # cannot confirm an explicitly selected thought level.
            return (
                (self.legacy or self.effective_effort == "default")
                and update.get("currentModelId") == self.model
            )

        try:
            config = options(update)
        except AgyError:
            return False
        models = list(_matching_options(config, "model"))
        levels = list(_matching_options(config, "thought_level"))
        if len(models) != 1 or models[0].get("currentValue") != self.model:
            return False
        # A second entry can reuse a category's custom ID without repeating its category.
        ids = [item.get("id") for item in config]
        if ids.count(models[0]["id"]) != 1:
            return False
        expected = self.default_level if self.effective_effort == "default" else self.effective_effort
        if expected is None:
            return not levels
        return (
            len(levels) == 1
            and levels[0]["id"] != models[0]["id"]
            and ids.count(levels[0]["id"]) == 1
            and levels[0].get("currentValue") == expected
        )


def split_model_effort(model: str) -> tuple[str, str | None]:
    if not isinstance(model, str):
        return model, None
    base, _, suffix = model.rpartition("-")
    if base and not base.endswith("/") and suffix in EXPLICIT_THOUGHT_LEVELS:
        return base, suffix
    return model, None


def model_variant(model: str, option_models: dict, names: dict) -> tuple[str, str | None]:
    """Recognize aliases only when the CLI offers their Gemini base on its selector."""
    if model not in option_models:
        base, suffix = split_model_effort(model)
        if suffix and base in option_models and base in names:
            return base, suffix
    return model, None


def _objects(container, key):
    if not isinstance(container, dict):
        raise AgyError("PROTOCOL", "ACP 模型目录或选项必须是对象。")
    entries = container.get(key, [])
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise AgyError("PROTOCOL", "ACP 模型目录或选项列表无效。")
    return entries


def _model_data(result):
    models = result.get("models", {})
    if not isinstance(models, dict):
        raise AgyError("PROTOCOL", "ACP 模型目录必须是对象。")
    return models


def options(result: dict) -> list[dict]:
    entries = _objects(result, "configOptions")
    for item in entries:
        if item.get("category") in ("model", "thought_level") or item.get("id") in ("model", "thought_level"):
            if not isinstance(item.get("id"), str) or not item["id"]:
                raise AgyError("PROTOCOL", "ACP 模型选项缺少有效 ID。")
            if item.get("currentValue") is not None and not isinstance(item["currentValue"], str):
                raise AgyError("PROTOCOL", "ACP 模型选项当前值无效。")
    return entries


def _matching_options(config: list[dict], category: str):
    return (opt for opt in config if opt.get("id") == category or opt.get("category") == category)


def find_option(config: list[dict], category: str) -> dict | None:
    return next(_matching_options(config, category), None)


def choices(option: dict | None) -> dict[str, str]:
    found = {}
    if not option:
        return found
    for item in _objects(option, "options"):
        if isinstance(item.get("value"), str):
            found[item["value"]] = str(item.get("name", item["value"]))
        else:
            found.update(choices(item))  # ACP grouped select options
    return found


def catalog_names(result: dict) -> dict[str, str]:
    option_models = choices(find_option(options(result), "model"))
    found = dict(option_models)
    model_data = _model_data(result)
    for model in _objects(model_data, "availableModels"):
        if isinstance(model, dict) and isinstance(model.get("modelId"), str):
            found[model["modelId"]] = str(model.get("name", model["modelId"]))
    # Name as well as id is checked because upstream ids can be opaque.
    ids = {
        key: name
        for key, name in found.items()
        if "gemini" in key.lower() or "gemini" in name.lower()
    }
    if option_models:
        ids = {
            key: name for key, name in ids.items()
            if key in option_models or model_variant(key, option_models, ids)[1]
        }
    if not ids:
        raise AgyError(
            "NO_MODELS",
            "当前 ACP 目录没有 Gemini 模型，请检查 CLI 登录与账号模型权限。",
        )
    return ids


def catalog(result: dict) -> list[str]:
    return list(catalog_names(result))


async def select(
    client: AcpClient,
    result: dict,
    model: str,
    effort: str,
    *,
    fallback_effort: str = "default",
    strict_conflict: bool = False,
) -> list[dict]:
    client.confirmed_model = None
    client.model_selection = None
    if effort not in VALID_THOUGHT_LEVELS or fallback_effort not in VALID_THOUGHT_LEVELS:
        raise AgyError("CONFIG", "思考强度应为 default/low/medium/high/xhigh。")
    names = catalog_names(result)
    config = options(result)
    model_option = find_option(config, "model")
    option_models = choices(model_option)
    model, suffix = model_variant(model, option_models, names)
    if model not in names:
        raise AgyError("MODEL", "所选模型不在当前 Gemini 目录中，请重新获取模型列表。")
    if suffix:
        if effort == "default":
            effort = suffix
        elif effort != suffix:
            if strict_conflict:
                raise AgyError("CONFIG", "所选模型变体已指定思考档位，请匹配该档位或改选基础模型。")
            # The standalone probe rejects conflicts before reaching the host logger.
            from astrbot.api import logger

            logger.warning("AGY 使用显式思考档位覆盖模型变体的档位。")
    requested_effort = effort
    if effort == "default":
        effort = fallback_effort
    modern = bool(option_models)
    current = model_option.get("currentValue") if modern else _model_data(result).get("currentModelId")
    confirmed = current == model
    if current != model:
        if modern:
            changed = await client.set_option(model_option["id"], model)
            # Thought-level choices are specific to the newly selected model.
            config = options(changed)
            actual = find_option(config, "model")
            confirmed = bool(actual and actual.get("currentValue") == model)
            if actual and actual.get("currentValue") not in {None, model}:
                raise AgyError("MODEL", "AGY 未切换到请求的模型。")
        elif (result.get("models") or {}).get("availableModels"):
            changed = await client.request(
                "session/set_model",
                {"sessionId": client.session_id, "modelId": model},
                client.settings.startup_timeout,
            )
            # Legacy set_model may not report updated config options. Do not
            # advertise or apply the previous model's thought levels in that case.
            config = options(changed)
            reported = (find_option(config, "model") or {}).get("currentValue")
            current_id = _model_data(changed).get("currentModelId")
            if any(value is not None and value != model for value in (reported, current_id)):
                raise AgyError("MODEL", "AGY 未切换到请求的模型。")
            confirmed = model in (reported, current_id)
        else:
            raise AgyError("UNSUPPORTED", "此 CLI 没有提供模型选择能力。")
    if effort != "default":
        level = find_option(config, "thought_level")
        if not level or effort not in choices(level):
            raise AgyError(
                "UNSUPPORTED",
                f"当前模型不支持思考档位 {effort}，请选择 CLI 实际支持的档位。",
            )
        if level.get("currentValue") != effort:
            changed = options(await client.set_option(level["id"], effort))
            updated_model = find_option(changed, "model")
            if updated_model:
                actual_model = updated_model.get("currentValue")
                confirmed = actual_model == model
                if actual_model is not None and not confirmed:
                    raise AgyError("MODEL", "AGY 切换思考档位后模型不匹配。")
            actual = find_option(changed, "thought_level")
            if actual and actual.get("currentValue") not in {None, effort}:
                raise AgyError("UNSUPPORTED", "AGY 未应用所选思考档位。")
            # Partial receipts may omit thought_level. Preserve the already
            # observed choices for this model in that case.
            if actual:
                config = changed
    client.confirmed_model = model if confirmed else None
    # With no explicit level, the CLI keeps its own default for the selected model.
    default_level = find_option(config, "thought_level") if effort == "default" else None
    client.model_selection = ModelSelection(
        model, requested_effort, effort,
        default_level=default_level.get("currentValue") if default_level else None,
        legacy=not modern,
    )
    return config
