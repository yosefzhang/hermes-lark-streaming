"""读取 Hermes 配置. 刷新: /aowen config reload 或重启网关. 不做 mtime 检测."""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import yaml

try:
    # Hermes 主流程：遵循 context-local profile → HERMES_HOME → 平台默认目录。
    from hermes_constants import get_hermes_home, hermes_home_key
except ImportError:  # standalone CLI / 最小测试环境（非 Hermes 运行时）
    def get_hermes_home() -> Path:
        configured = os.environ.get("HERMES_HOME", "").strip()
        if configured:
            return Path(configured).expanduser()
        if os.name == "nt":
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            return base / "hermes"
        return Path.home() / ".hermes"

    def hermes_home_key(path: str | Path | None = None) -> str:
        candidate = Path(path) if path is not None else get_hermes_home()
        return os.path.normcase(str(candidate.expanduser().resolve(strict=False)))

try:
    from gateway.platforms._shared import get_scoped_secret
except ImportError:  # standalone CLI / 最小测试环境（非 Hermes 运行时）
    def get_scoped_secret(name: str, default: Any = None, **_kwargs: Any) -> Any:
        return os.environ.get(name, default)

_logger = logging.getLogger("hermes_lark_streaming")

# 出站/投递侧没有 profile override：hermes core 的注释写明 adapter 的 delivery side
# "runs after the routed turn scope was reset"，此时 get_hermes_home() 回落到
# installation root（本机 = 顶层 config.yaml，里面只有 V1 的 hermes_lark_streaming 节），
# 于是 width_mode 静默回落 default(600px)、footer 吃默认字段表。
# 适配器在构卡时用这个 contextvar 显式钉住本 profile 的 home，不再依赖环境是否在 scope 内。
_HOME_HINT: ContextVar[str | None] = ContextVar("hls_config_home_hint", default=None)


@contextmanager
def config_home_scope(home: "str | Path | None"):
    """临时把配置来源钉死在 *home*（None = 沿用框架解析结果，零副作用）。"""
    if not home:
        yield
        return
    token = _HOME_HINT.set(str(home))
    try:
        yield
    finally:
        _HOME_HINT.reset(token)


def _get_hermes_config_path() -> Path:
    """返回当前 profile 的 Hermes 配置文件路径。

    多 profile 下必须走 hermes_constants.get_hermes_home()：gateway 用
    context-local override 切 profile（set_hermes_home_override 明确声明
    "Deliberately does not mutate os.environ"），只读 HERMES_HOME 环境变量
    会一直是 installation root，读不到 profile 自己的 config.yaml。
    ``_HOME_HINT`` 优先：出站侧（投递）没有 override 时由适配器用
    ``config_home_scope()`` 显式钉住 profile home。
    """
    hint = _HOME_HINT.get()
    if hint:
        return Path(hint) / "config.yaml"
    return get_hermes_home() / "config.yaml"

def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.lower() in ("true", "1", "yes", "on")
    if isinstance(val, (int, float)):
        return val != 0
    return default

def _to_int(val: Any, default: int) -> int:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        # int(float('inf')/'nan') raises OverflowError/ValueError.
        try:
            return int(val)
        except (OverflowError, ValueError):
            _logger.warning("HLS: config float value %r cannot convert to int, using default %d", val, default)
            return default
    if isinstance(val, str):
        try:
            return int(val)
        except ValueError:
            _logger.warning("HLS: config value %r is not a valid int, using default %d", val, default)
            return default
    return default

class Config:
    """按 Hermes profile 隔离的配置缓存；同 profile 的 reload 对所有持有者生效。"""

    _instance: Config | None = None
    _instances: dict[str, Config] = {}
    _registry_lock = threading.Lock()

    def __new__(cls) -> Config:
        # 旧测试与 /aowen 清理入口把 _instance 置 None 表示重置全部缓存。
        with cls._registry_lock:
            if cls._instance is None:
                cls._instances.clear()
            key = hermes_home_key()
            instance = cls._instances.get(key)
            if instance is None:
                instance = super().__new__(cls)
                instance._initialized = False
                cls._instances[key] = instance
            cls._instance = instance
            return instance

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return
        # _raw: 显式注入/测试覆盖层 —— 非 None 时优先返回，不走 profile 缓存
        self._raw: dict[str, Any] | None = None
        # _cache: 按 config 文件路径分键缓存。multiplex 模式下同一进程服务多个
        # profile（context-local HERMES_HOME override 随回合切换），单份缓存会串配置。
        self._cache: dict[str, dict[str, Any]] = {}
        # _lock: Config singleton shared across event-loop + worker threads.
        self._lock = threading.Lock()
        self._initialized = True

    def reload(self) -> None:
        """Force reload from disk. Called by /aowen config reload."""
        with self._lock:
            self._raw = None
            self._cache.clear()
        _logger.info("HLS: config reload triggered — caches cleared")

    @property
    def streaming_panel_expanded(self) -> bool:
        """与 V1 panel_expanded 独立（后者已随 V1 移除）."""
        sec = self._plugin_sec()
        return _to_bool(sec.get("streaming_panel_expanded", False))

    @property
    def print_strategy(self) -> str:
        """"fast" 或 "delay". 默认 delay."""
        sec = self._plugin_sec()
        strategy = sec.get("print_strategy", "delay")
        return strategy if strategy in ("fast", "delay") else "delay"

    @property
    def print_step(self) -> int:
        """飞书打字机每次渲染字符数. 默认 4, 范围 1~10."""
        sec = self._plugin_sec()
        val = _to_int(sec.get("print_step", 4), default=4)
        return max(1, min(10, val))

    @property
    def width_mode(self) -> str | int:
        """卡片宽度: "default"(600px), "compact"(400px), "fill"(撑满窗口), 或自定义像素值."""
        val = self._plugin_sec().get("width_mode", "default")
        if isinstance(val, bool):
            return "default"
        if isinstance(val, int) and val > 0:
            return val
        if isinstance(val, str):
            stripped = val.strip().lower()
            if stripped in ("default", "compact", "fill"):
                return stripped
            try:
                n = int(stripped)
                if n > 0:
                    return n
            except ValueError:
                pass
        return "default"

    @property
    def feishu_app_id(self) -> str:
        return str(self._platform_cfg().get("app_id", ""))

    @property
    def feishu_app_secret(self) -> str:
        return str(self._platform_cfg().get("app_secret", ""))

    @property
    def card_duration_sec(self) -> int:
        # v2.0.21（审计 R4）：下限钟制 60s——负值/极小值会让 engine._gc 的
        # 「未定稿状态空闲超 TTL 回收」对活跃回合恒真（idle > ttl 恒成立），
        # 状态表即时蒸发 → 下帧建新卡（断卡/双卡，gateway19 事故同族）。
        # print_step 1~10 钉制同款先例；上游配置异常不应炸主流程。
        return max(60, _to_int(self._plugin_sec().get("card_ttl_sec", 600), default=600))

    @property
    def footer_fields(self) -> list[list[str]]:
        sec = self._plugin_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return self._default_footer_fields()
        fields = footer.get("fields")
        if not fields:
            return self._default_footer_fields()
        if not isinstance(fields, list):
            return self._default_footer_fields()
        if fields and isinstance(fields[0], str):
            return [fields]
        # v2.0.21（审计 R8）：畸形行校验——fields 必须是 [[str, ...], ...]。
        # 此前 dict/嵌套畸形原样透传 → 渲染层对非列表行静默产出空行、未知
        # 字段名静默 None，footer 行消失无任何日志。现在逐行校验：畸形行
        # 剧除 + warning 留痕，全畸形回落默认字段（不空 footer）。
        cleaned: list[list[str]] = []
        for row in fields:
            if (
                isinstance(row, list)
                and bool(row)
                and all(isinstance(f, str) and f.strip() for f in row)
            ):
                cleaned.append([str(f) for f in row])
            else:
                _logger.warning("HLS: config footer.fields invalid row %r dropped", row)
        return cleaned or self._default_footer_fields()

    @property
    def footer_reasoning_level(self) -> str:
        """v2.0.19：footer 推理等级显示值（"" = 不显示）.

        语义（用户需求）：``display.show_reasoning: true`` 且
        ``agent.reasoning_effort`` 解析出有效等级时，footer 的 ``reasoning``
        字段显示等级。等级值用官方解析器 ``hermes_constants.resolve_reasoning_config``
        （per-model override > 全局，与 agent 行为一致）；非 hermes 环境
        （如测试沙箱）import 失败 → ``""``。
        未配置/禁用/等级为空 → ``""``（显示层自动跳过该字段）。
        """
        raw = self._load()
        display = raw.get("display")
        if not (isinstance(display, dict) and _to_bool(display.get("show_reasoning", False))):
            return ""
        try:
            from hermes_constants import resolve_reasoning_config
        except ImportError:
            return ""
        rc = resolve_reasoning_config(raw, "")
        if not isinstance(rc, dict) or not rc.get("enabled"):
            return ""
        return str(rc.get("effort") or "").strip()

    @property
    def card_text_sizes(self) -> dict[str, dict[str, str]]:
        """v2.0.20：``card_style.text_size`` 自定义字号（完全 opt-in，默认零注入）.

        用户反馈（2026-10-16）：手机端字号观感变大，要求默认恢复之前观感。
        语义改为——未配置（默认）→ ``{}``：卡片不注入 ``config.style``、
        元素不带字号 token，payload 与 v2.0.18 逐字段一致（answer=normal_v2、
        aux=notation 字面值，观感零变化）。
        配置后 → answer/aux 两组各 default/pc/mobile 三档；用户未写的组/档位
        回落 v2.0.18 字面值枚举（answer→normal_v2、aux→notation），保证
        「只改用户写的档位，其余观感不动」，同时 style.text_size 中两个
        token 恒有完整定义（元素引用不落空）。值域为飞书卡片 2.0 官方
        13 档 token（heading-0 30px ~ x-small 10px），非法值由客户端回落 normal。
        """
        sec = self._plugin_sec()
        style = sec.get("card_style")
        if not isinstance(style, dict):
            return {}
        ts = style.get("text_size")
        if not isinstance(ts, dict) or not ts:
            return {}
        out: dict[str, dict[str, str]] = {}
        for key, fallbacks in (
            ("answer", {"default": "normal_v2", "pc": "normal_v2", "mobile": "normal_v2"}),
            ("aux", {"default": "notation", "pc": "notation", "mobile": "notation"}),
        ):
            group = ts.get(key)
            group = group if isinstance(group, dict) else {}
            out[key] = {slot: str(group.get(slot, dv) or dv) for slot, dv in fallbacks.items()}
        return out

    @property
    def footer_show_label(self) -> bool:
        sec = self._plugin_sec()
        footer = sec.get("footer", {})
        return _to_bool(footer.get("show_label", False))

    @property
    def footer_style(self) -> str:
        """页脚视觉风格（v2.1.4）：``plain``（默认，``·`` 分隔）| ``icon``（emoji 图标 + 全角空格）。

        未知/畸形值静默回落 ``plain``——页脚样式是装饰项，不该因为一处
        配置拼写把整张卡的页脚打没了。
        """
        sec = self._plugin_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return "plain"
        style = str(footer.get("style", "plain") or "plain").strip().lower()
        return style if style in ("plain", "icon") else "plain"

    @property
    def footer_agentloop_button(self) -> bool:
        """页脚「agent loop」按钮开关（v2.1.5，默认关）。

        True 时过程面板不再压在正文上方整块占位，而是折叠成页脚行尾的一个
        小按钮；点击后由卡片回调把面板 append 到卡片末尾。
        """
        sec = self._plugin_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return False
        return _to_bool(footer.get("agentloop_button", False))

    @property
    def native_streaming(self) -> bool:
        """v2.0.13：hermes native streaming 通道开关（默认 True）.

        True → 适配器声明 ``SUPPORTS_NATIVE_STREAMING``，答案流帧走官方
        native 帧通道（send_stream_frame）：segment-break finalize 被官方
        consumer 吞掉（gateway/stream_consumer_transport.py:389），工具边界
        不再封卡 → 单卡全回合（Task 18 报告 P1-B）。
        False → 整平台回到 edit-based 流（v2.0.12 行为）；部署灰度/一键回退。
        """
        sec = self._plugin_sec()
        return _to_bool(sec.get("native_streaming", True), default=True)
    # v2.0.31：native_streaming 配置键随原生通道回退一并退役——
    # supports_native_streaming() 一律 False（edit-based 与内置飞书同款），
    # 该键保留读取但不再被消费；下一大版可整体删除。

    @property
    def oneshot_cards(self) -> bool:
        """v2.0.14：回合外正式投递一次性卡片（默认 True）.

        True → 三类出站帧不再落原生 post 文本，改渲染为静态定稿卡：
        1. cron 投递族（metadata 带 ``job_id``，成功/失败/队列排水同源）
        2. 命令/回合外定稿（notify=True 且无活跃卡，锚点来源为 command 或
           无锚点；普通文本/媒体回合 final 不在此列——建 turn 卡）
        3. 主动投递（无标记 plain 且无活跃卡——与内置飞书同款直发卡片化）
        False → 全部落回原生路径（v2.0.13 行为，一键回退）。
        """
        sec = self._plugin_sec()
        return _to_bool(sec.get("oneshot_cards", True), default=True)

    @property
    def watchdog_idle_sec(self) -> float:
        """v2.0.32（审计 P1-1，用户确认）：孤儿卡看门狗静默阈值（默认 300）.

        背景：v2.0.21 硬编码 120s 在生产误封活跃回合（2026-11-08 16:05 铁证：
        回合存活、网关上下文压缩 300s+ 静默——16:00:33 压缩启动 → 16:05:01
        看门狗封卡 → 16:05:33 日志「compression still streaming after 300s」；
        11-07 12:19 同族）。提到 300s：5×429 冷却 60s 裕度、与压缩首个检查点
        同量级；长静默的工具执行/压缩期不再被误封。范围 60~1800 钉制——
        下限防 429 冷却期误伤，上限防真孤儿卡跑马灯过久；负值/非数值/超界
        按默认（card_duration_sec 下限钟制同款先例）。
        """
        sec = self._plugin_sec()
        try:
            val = float(sec.get("watchdog_idle_sec", 300.0))
        except (TypeError, ValueError):
            return 300.0
        return min(1800.0, max(60.0, val))

    @property
    def clarify_suspend_sec(self) -> float:
        """v2.0.26：clarify 暂停窗口秒数（默认 1.2；0 = 关闭，回 v2.0.25 行为）.

        背景：hermes 在 clarify 交互前强制 finalize 当前流
        （run_turn_runner.py:1404，WeCom 气泡模型语义），边界 finalize 与真
        回合终态到达 composer 时参数一致（text, finalize=True）。引擎把
        finalize 帧挂起本窗口：窗口内 send_clarify 到达 → 确认为 clarify
        边界（卡片保持流式态等回调，回调后同一张卡续流）；到期无 send_clarify
        → 真落定（普通回合仅 footer/关流式延迟本秒数）。
        实测边界 finalize → send_clarify 间隔 <200ms（2026-10-27 13:20 用户
        回合日志），1.2s 裕度充分；负值/非数值按默认。
        """
        sec = self._plugin_sec()
        try:
            val = float(sec.get("clarify_suspend_sec", 1.2))
        except (TypeError, ValueError):
            return 1.2
        return val if val > 0 else 0.0

    def _default_footer_fields(self) -> list[list[str]]:
        # v2.0.21（审计 R10）：与 finalize._DEFAULT_FOOTER_FIELDS 对齐为同一
        # 事实源 [status/elapsed/model/provider(+reasoning)]。此前默认表多列
        # cost/compression_exhausted——两字段在 V2 契约下数据不可达（Task 26
        # 定案：官方 hook/帧契约均无 usage 数据），渲染层永远静默跳过，收录
        # 在默认表只误导显式配置用户；渲染层仍保留两字段分支（未来数据通道
        # 开放自动生效）。provider 为 V1 补丁回归（v2.1.1）。
        base = ["status", "elapsed", "model", "provider"]
        if self.footer_reasoning_level:
            base.append("reasoning")
        return [base]

    @property
    def env_app_id(self) -> str:
        for name in ("FEISHU_APP_ID", "LARK_APP_ID"):
            value = str(get_scoped_secret(name, "") or "").strip()
            if value:
                return value
        return ""

    @property
    def env_app_secret(self) -> str:
        for name in ("FEISHU_APP_SECRET", "LARK_APP_SECRET"):
            value = str(get_scoped_secret(name, "") or "").strip()
            if value:
                return value
        return ""

    def _plugin_sec(self) -> dict[str, Any]:
        raw = self._load()
        sec = raw.get("feishu_streaming") or raw.get("hermes_lark_streaming")
        if isinstance(sec, dict):
            return sec
        return {}

    def _platform_cfg(self) -> dict[str, Any]:
        """按 scoped env → 当前平台 extra → V1 旧配置的顺序读取凭证。"""
        raw = self._load()
        platforms = raw.get("platforms")
        extra: dict[str, Any] = {}
        if isinstance(platforms, dict):
            current = platforms.get("feishu-streaming")
            if isinstance(current, dict) and isinstance(current.get("extra"), dict):
                extra = current["extra"]
        app_id = self.env_app_id or str(extra.get("app_id") or "").strip()
        app_secret = self.env_app_secret or str(extra.get("app_secret") or "").strip()
        if app_id and app_secret:
            return {"app_id": app_id, "app_secret": app_secret}
        # V1 兼容：旧版把凭证放在顶层 feishu/lark。
        for key in ("feishu", "lark"):
            pf = raw.get(key)
            if isinstance(pf, dict) and pf.get("app_id") and pf.get("app_secret"):
                return pf
        return {}

    def _load(self) -> dict[str, Any]:
        config_path = _get_hermes_config_path()
        cache_key = str(config_path)
        with self._lock:
            if self._raw is not None:
                return self._raw
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached
            data: dict[str, Any] = {}
            if config_path.exists():
                try:
                    text = config_path.read_text(encoding="utf-8")
                    loaded = yaml.safe_load(text)
                    # 上游 v2.0.35 语义：非 mapping（list/str/None）一律当空配置
                    data = loaded if isinstance(loaded, dict) else {}
                except yaml.YAMLError:
                    _logger.warning("HLS: config YAML syntax error in %s, using empty config", config_path)
                    data = {}
                except (OSError, UnicodeDecodeError):
                    _logger.warning("HLS: config file read error in %s, using empty config", config_path)
                    data = {}
            self._cache[cache_key] = data
            return data
