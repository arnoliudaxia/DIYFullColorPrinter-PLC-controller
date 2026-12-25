# -*- coding: utf-8 -*-
"""
设备远程控制程序
协议：TCP / ASCII 指令
  轴移动:  x=100 (绝对)  x+10 / x-5 (增量)，轴指令字母使用小写（y/z 同理）
  UV 灯:   D (状态翻转)
  滚子:    G (状态翻转)
设备每隔几秒主动上报状态帧，例如：
  POS:X=+014.88,Y=+000.00,Z=+000.00,A=+000.00,B=+000.00,D=0,G=0,CMD=IDLE
 行程范围: X [-38, 232]  Y [-7, 123]  Z [-65, 119.5]
 多条指令间隔 >= 50ms（程序内置发送队列自动保证）

附加：扫描服务器双向连接（主动 127.0.0.1:19090 / 反向监听 127.0.0.1:19091），共用单个命令/事件通道。
  连接成功后服务器发送: NETSCAN_SERVER_READY
  闪喷命令 FLASH，回复单行: OK FLASH BEFORE=OFF AFTER=ON（回送修改前/后的闪喷状态）
  压墨命令 PRESS_INK <秒数>，完成回送: OK PRESS_INK SECONDS=.. RESULT=COMPLETED STATE=OFF
    请手动刮墨→点击确定后 Z 回升→继续闪喷（Z 下降量/压墨时长在 config.toml 配置）
"""

import ctypes
import json
import os
import queue
import re
import socket
import threading
import time
import tkinter as tk
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk, messagebox

from encoder_reset import EncoderResetWorkflow

# ---------- 协议常量 ----------

DEFAULT_HOST = "192.168.1.88"
DEFAULT_PORT = 2001
MIN_INTERVAL = 0.05  # 指令最小间隔 50ms
POS_TOLERANCE = 0.1  # 判定到达目标位置的容差

# 扫描服务器连接
SCAN_HOST = "127.0.0.1"
SCAN_PORT = 19090
SCAN_LISTENER_HOST = "127.0.0.1"
SCAN_LISTENER_PORT = 19091
SCAN_READY = "NETSCAN_SERVER_READY"  # 连接成功后服务器发送的就绪帧
CMD_FLASH = "FLASH"                  # 闪喷命令
FLASH_ACCEPTED = "OK FLASH_ACCEPTED" # 旧版闪喷接受回复（兼容）
DEFAULT_FLASH_INTERVAL = 10          # 默认闪喷间隔（X 到达终点的次数）
# 闪喷回复（机器可解析单行）: OK FLASH BEFORE=OFF AFTER=ON
FLASH_RESPONSE_PATTERN = re.compile(r"OK FLASH BEFORE=(\w+) AFTER=(\w+)")
# 服务器主动事件: 图层开始 / PASS 就绪
START_JOB_PATTERN = re.compile(r"EVENT START_JOB TOTAL_LAYERS=(\d+)")
PRINT_JOB_COMPLETED_PATTERN = re.compile(
    r"EVENT PRINT_JOB_COMPLETED TOTAL_LAYERS=(\d+)")
LAYER_START_PATTERN = re.compile(r"EVENT LAYER_START LAYER=(\d+)")
PASS_READY_PATTERN = re.compile(
    # STEP 由扫描服务器以微米表示，可能带小数（例如 -8.975）。
    r"EVENT PASS_READY CURRENT=(\d+) TOTAL=(\d+) STEP=([+-]?\d+(?:\.\d+)?) EMPTY=(\d+)")
PASS_PREVIEW_PATTERN = re.compile(
    r"EVENT PASS_PREVIEW LAYER=(\d+) FROM=(\d+) NEXT=(\d+) TOTAL=(\d+) STEP=([+-]?\d+)")
PASS_ARM_FAILED_PATTERN = re.compile(r"EVENT PASS_ARM_FAILED LAYER=(\d+) CURRENT=(\d+)")

# ---------- 配置文件 ----------

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.toml")

_DEFAULT_AXIS_LIMITS = {
    "X": (-10.0, 230.0),
    "Y": (-5.0, 120.0),
    "Z": (-60.0, 125.0),
}
_DEFAULT_X_HOME = 0.0
_DEFAULT_X_ZERO = 1.0
_DEFAULT_X_END = 220.0
_DEFAULT_UV_OFFSET = 120.0
_DEFAULT_Y_HOME = 0.0
_DEFAULT_X_SPEED_OUTBOUND = 60
_DEFAULT_X_SPEED_RETURN = 90


def _load_config() -> dict:
    """读取 config.toml；缺失或格式错误时返回空 dict（使用默认值）"""
    try:
        import tomllib
        with open(CONFIG_PATH, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError, ImportError):
        return {}


def _load_server_endpoint(cfg: dict, section: str, default_host: str,
                          default_port: int):
    """Load a server host/port pair from config.toml."""
    host, port = default_host, default_port
    try:
        raw = cfg.get(section, {})
        value = str(raw.get("host", raw.get("ip", host))).strip()
        if value:
            host = value
        parsed = int(raw.get("port", port))
        if 1 <= parsed <= 65535:
            port = parsed
    except (AttributeError, TypeError, ValueError):
        pass
    return host, port


def _load_axis_limits(cfg: dict) -> dict:
    limits = dict(_DEFAULT_AXIS_LIMITS)
    try:
        for axis, v in cfg["axis_limits"].items():
            limits[axis.upper()] = (float(v["min"]), float(v["max"]))
    except (KeyError, TypeError, ValueError):
        pass
    return limits


def _load_cycle_endpoints(cfg: dict):
    home, end = _DEFAULT_X_HOME, _DEFAULT_X_END
    try:
        home = float(cfg["auto_cycle"]["x_home"])
        end = float(cfg["auto_cycle"]["x_end"])
    except (KeyError, TypeError, ValueError):
        pass
    return home, end


def _load_uv_offset(cfg: dict) -> float:
    try:
        value = float(cfg["auto_cycle"].get("uv_offset", _DEFAULT_UV_OFFSET))
        return value if value >= 0 else _DEFAULT_UV_OFFSET
    except (KeyError, TypeError, ValueError):
        return _DEFAULT_UV_OFFSET


def _load_y_home(cfg: dict) -> float:
    """prehome 阶段 X 到位后使用的 Y 起始位置。"""
    try:
        value = float(cfg["auto_cycle"].get("y_home", _DEFAULT_Y_HOME))
        return value
    except (KeyError, TypeError, ValueError):
        return _DEFAULT_Y_HOME


_DEFAULT_Y_TIMEOUT_MS = 10000


def _load_y_timeout_ms(cfg: dict) -> int:
    """自动流程 Y 运动指令发出后的到位超时时间（ms），超时未到位自动重发指令。

    0 表示关闭重发，只做无限等待。
    """
    try:
        ms = int(float(cfg["auto_cycle"].get("y_timeout_ms", _DEFAULT_Y_TIMEOUT_MS)))
        if ms < 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        ms = _DEFAULT_Y_TIMEOUT_MS
    return ms


_DEFAULT_HTTP_HOST = "0.0.0.0"
_DEFAULT_HTTP_PORT = 8080


def _load_http_api(cfg: dict):
    """HTTP 进度查询 API 的监听地址。GET /progress 返回打印/PASS 进度 JSON。"""
    host, port = _DEFAULT_HTTP_HOST, _DEFAULT_HTTP_PORT
    try:
        section = cfg.get("http_api", {})
        host = str(section.get("host", host))
        port = int(section.get("port", port))
        if not (1 <= port <= 65535):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        host, port = _DEFAULT_HTTP_HOST, _DEFAULT_HTTP_PORT
    return host, port


def _load_x_speeds(cfg: dict):
    """Load X-axis outbound (home→end) and return (end→home) speeds.

    只校验下限（>=1），上限交由设备自己约束，代码不做限制。
    """
    outbound, return_speed = _DEFAULT_X_SPEED_OUTBOUND, _DEFAULT_X_SPEED_RETURN
    try:
        section = cfg.get("auto_cycle", {})
        outbound = int(section.get("x_speed_outbound", outbound))
        return_speed = int(section.get("x_speed_return", return_speed))
        if outbound < 1 or return_speed < 1:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        outbound, return_speed = _DEFAULT_X_SPEED_OUTBOUND, _DEFAULT_X_SPEED_RETURN
    return outbound, return_speed





def _load_x_zero(cfg: dict) -> float:
    """X 轴零点位置预设（mm）。"""
    try:
        value = float(cfg["auto_cycle"].get("x_zero", _DEFAULT_X_ZERO))
        return value
    except (KeyError, TypeError, ValueError):
        return _DEFAULT_X_ZERO

_DEFAULT_PASS_STOP_WAIT_SECONDS = 2.0


def _load_pass_stop_wait_seconds(cfg: dict) -> float:
    """PASS 到达 X 终点后的等待时间（秒），来自 auto_cycle.pass_stop_wait_seconds。"""
    try:
        seconds = float(cfg["auto_cycle"]["pass_stop_wait_seconds"])
        if seconds < 0:
            raise ValueError
        return seconds
    except (KeyError, TypeError, ValueError):
        return _DEFAULT_PASS_STOP_WAIT_SECONDS


_DEFAULT_JOG_STEPS = (1, 5, 10, 50)


def _load_jog_steps(cfg: dict) -> tuple:
    steps = _DEFAULT_JOG_STEPS
    try:
        raw = cfg["jog"]["steps"]
        parsed = []
        for s in raw:
            f = float(s)
            parsed.append(int(f) if f.is_integer() else f)
        if not parsed:
            raise ValueError
        steps = tuple(parsed)
    except (KeyError, TypeError, ValueError):
        pass
    return steps


_DEFAULT_Z_LAYERS = 200   # 默认"200 层 0.5mm"
_DEFAULT_Z_STEP = 0.5


def _load_z_step(cfg: dict):
    """Z 下降: (触发阈值, 下降量)，阈值由 layers 直接决定"""
    layers, step = _DEFAULT_Z_LAYERS, _DEFAULT_Z_STEP
    try:
        layers = int(float(cfg["z_step"]["layers"]))
        step = float(cfg["z_step"]["step"])
        if layers < 1 or step <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        pass
    return layers, step


TIMED_FLASH_MS = 2000
TIMED_FLASH_ACK_TIMEOUT_MS = 5000  # 共用定时闪喷的开、关确认保护
_DEFAULT_FLASH_X_OFFSET = 0.0


def _load_flash_interval(cfg: dict) -> int:
    """维护闪喷间隔，单位为累计 X 到达终点次数。"""
    interval = DEFAULT_FLASH_INTERVAL
    try:
        raw_interval = cfg["flash"]["interval"]
        if isinstance(raw_interval, bool) or not isinstance(raw_interval, int):
            raise ValueError
        interval = raw_interval
        if interval < 1:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        interval = DEFAULT_FLASH_INTERVAL
    return interval


def _load_flash_x_offset(cfg: dict) -> float:
    """维护闪喷前 X 轴正向偏移量（mm）。"""
    offset = _DEFAULT_FLASH_X_OFFSET
    try:
        offset = float(cfg["flash"]["x_offset"])
        if offset < 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        offset = _DEFAULT_FLASH_X_OFFSET
    return offset


_DEFAULT_PRESS_Z_PRESET = 70.0
_DEFAULT_PRESS_INK_DURATIONS = (2.0, 5.0, 10.0)  # 压墨时长可选值 (s)
_DEFAULT_PRINT_Z = 125.0  # Z 轴预设"打印高度" (mm)


def _load_print_z(cfg: dict) -> float:
    """Z 轴预设"打印高度"按钮位置 (mm)，来自 z_presets.print_z。"""
    try:
        value = float(cfg["z_presets"].get("print_z", _DEFAULT_PRINT_Z))
        return value
    except (KeyError, TypeError, ValueError):
        return _DEFAULT_PRINT_Z


def _load_press_ink(cfg: dict):
    press_z = _DEFAULT_PRESS_Z_PRESET
    try:
        press_z = float(cfg["press_ink"]["press_z"])
    except (KeyError, TypeError, ValueError):
        pass
    return press_z


def _load_press_ink_durations(cfg: dict) -> tuple:
    durations = _DEFAULT_PRESS_INK_DURATIONS
    try:
        raw = cfg["press_ink"]["durations"]
        durations = tuple(float(v) for v in raw)
        if not durations or any(v <= 0 or v > 3600 for v in durations):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        pass
    return durations


_DEFAULT_UI_SCALE = 1.6
_DEFAULT_WIN_SIZE = (860, 520)
_DEFAULT_COL_WIDTHS = (420.0, 440.0)  # 两列布局: (左列宽, 右列宽) 逻辑像素


def _load_ui(cfg: dict):
    scale, win = _DEFAULT_UI_SCALE, _DEFAULT_WIN_SIZE
    col_widths = _DEFAULT_COL_WIDTHS
    try:
        scale = float(cfg["ui"]["scale"])
        size = cfg["ui"]["window_size"]
        win = (int(float(size[0])), int(float(size[1])))
        raw = cfg["ui"]["column_widths"]
        col_widths = tuple(float(v) for v in raw)
        if scale <= 0 or min(win) <= 0 or len(col_widths) != 2 or min(col_widths) <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        pass
    return scale, win, col_widths


_CONFIG = _load_config()
DEVICE_HOST, DEVICE_PORT = _load_server_endpoint(_CONFIG, "PLC_server", DEFAULT_HOST, DEFAULT_PORT)
SCAN_SERVER_HOST, SCAN_SERVER_PORT = _load_server_endpoint(_CONFIG, "printer_server", SCAN_HOST, SCAN_PORT)
SCAN_LISTEN_HOST, SCAN_LISTEN_PORT = _load_server_endpoint(
    _CONFIG, "printer_listener", SCAN_LISTENER_HOST, SCAN_LISTENER_PORT)
AXIS_LIMITS = _load_axis_limits(_CONFIG)
X_HOME, X_END = _load_cycle_endpoints(_CONFIG)
UV_OFFSET_DEFAULT = _load_uv_offset(_CONFIG)
Y_HOME = _load_y_home(_CONFIG)
Y_TIMEOUT_MS = _load_y_timeout_ms(_CONFIG)
HTTP_API_HOST, HTTP_API_PORT = _load_http_api(_CONFIG)
X_SPEED_OUTBOUND, X_SPEED_RETURN = _load_x_speeds(_CONFIG)
X_ZERO = _load_x_zero(_CONFIG)
PASS_STOP_WAIT_SECONDS = _load_pass_stop_wait_seconds(_CONFIG)
PASS_STOP_WAIT_MS = int(round(PASS_STOP_WAIT_SECONDS * 1000))
JOG_STEPS = _load_jog_steps(_CONFIG)
X_CYCLE_COUNT_LIMIT, X_CYCLE_Z_STEP = _load_z_step(_CONFIG)
FLASH_INTERVAL_DEFAULT = _load_flash_interval(_CONFIG)
FLASH_X_OFFSET = _load_flash_x_offset(_CONFIG)
PRESS_INK_Z_PRESET = _load_press_ink(_CONFIG)
PRESS_INK_DURATIONS = _load_press_ink_durations(_CONFIG)
PRINT_Z = _load_print_z(_CONFIG)
UI_SCALE, WIN_SIZE, COL_WIDTHS = _load_ui(_CONFIG)

# 点动按钮文字: {轴: (负方向, 正方向)}，保留正负号
JOG_LABELS = {
    "X": ("-右", "+左"),
    "Y": ("-人后", "+人前"),
    "Z": ("-下", "+上"),
}

CMD_UV_LAMP = "D"
CMD_ROLLER = "G"
CMD_ESTOP = "q"  # 急停：打断所有运动指令

# 自动循环全部完成后的提示音
FINISH_SOUND = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "assets", "freesound_community-goodresult-82807.mp3")
# 自动压墨时循环播放的警告音
INK_WARNING_SOUND = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "assets", "warning.mp3")

# 状态帧: POS:X=+014.88,Y=+000.00,Z=+000.00,A=+000.00,B=+000.00,D=0,G=0,CMD=IDLE
STATUS_PATTERN = re.compile(
    r"POS:X=([+-]?\d+(?:\.\d+)?),Y=([+-]?\d+(?:\.\d+)?),Z=([+-]?\d+(?:\.\d+)?)"
    r",A=([+-]?\d+(?:\.\d+)?),B=([+-]?\d+(?:\.\d+)?)"
    r",D=(\d+),G=(\d+),CMD=([A-Z0-9_]+)")

# 命令回报以换行结束（或紧接 POS 帧），避免把分包中的错误码截短。
COMMAND_REPLY_PATTERN = re.compile(
    r"(?<![A-Z0-9_])(OK|ERR,[^\r\n]+?)(?=\r?\n|POS:)")


def command_frame(cmd: str) -> bytes:
    """新 PLC 协议按 CRLF 分帧；统一补齐结束符，避免命令滞留缓冲。"""
    data = cmd.encode("ascii")
    return data if data.endswith(b"\n") else data + b"\r\n"


def fmt_pos(value: float) -> str:
    """位置数值格式化：整数不带小数点"""
    return str(int(value)) if value == int(value) else str(value)


def fmt_duration(seconds: float) -> str:
    """秒数格式化为 HH:MM:SS"""
    s = int(round(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def make_progress_handler(window):
    """HTTP 进度查询处理器：GET /progress 返回打印/PASS 进度 JSON。"""
    class ProgressHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path not in ("/", "/progress"):
                self.send_error(404, "Not Found")
                return
            if path == "/":
                payload = {"endpoints": ["/progress"]}
            else:
                payload = window.progress_snapshot()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # 静默 HTTP 访问日志，避免刷屏

    return ProgressHandler


# ---------- TCP 收发器 ----------

class TcpSender:
    """TCP 连接 + 发送队列（指令间隔 >= 50ms）+ 接收线程（状态/命令回报）"""

    ACK_TIMEOUT = 0.5  # 秒；PLC 回报没有命令编号，同一连接一次只等一条
    # 只重发绝对位置和有效速度。相对位移、D/G 翻转重复执行会改变结果。
    RETRYABLE = re.compile(r"(?:[xyz]=[+-]?\d+(?:\.\d+)?|[Vv]=(?:[1-9]\d?|100))")

    def __init__(self, on_sent, on_state_change, on_receive, on_response=None,
                 on_motion_error=None):
        self.sock = None
        self.connected = False
        self._queue = queue.Queue()
        self._worker = None
        self._outstanding = 0
        self._lock = threading.Lock()
        self._ack = threading.Condition(self._lock)
        self._waiting_since = None
        self._reply = None
        self._generation = 0
        self._motion_generation = 0
        self.on_sent = on_sent                  # func(str) 指令已发出
        self.on_state_change = on_state_change  # func(bool, str)
        self.on_receive = on_receive            # func(str, socket, monotonic) 收到状态帧
        self.on_response = on_response          # func(str, socket) 收到 OK / ERR,...
        self.on_motion_error = on_motion_error

    def connect(self, host: str, port: int) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3)
            sock.connect((host, port))
            sock.settimeout(0.5)
            with self._lock:
                self.sock = sock
                self.connected = True
            if self._worker is None:
                self._worker = threading.Thread(target=self._send_loop, daemon=True)
                self._worker.start()
            threading.Thread(target=self._recv_loop, args=(sock,), daemon=True).start()
            self.on_state_change(True, f"已连接 {host}:{port}")
            return True
        except Exception as e:
            self.on_state_change(False, f"连接失败: {e}")
            return False

    def disconnect(self, expected_sock=None):
        with self._lock:
            if expected_sock is not None and self.sock is not expected_sock:
                return
            self.connected = False
            sock, self.sock = self.sock, None
            self._ack.notify_all()
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        self.on_state_change(False, "已断开连接")

    @property
    def idle(self):
        with self._lock:
            return self._outstanding == 0

    def send_command(self, cmd: str, safety=None, on_sent=None, sent_event=None):
        """入队不是到位确认；维护命令额外绑定取消标记、socket 和发送回调。"""
        with self._lock:
            if (not self.connected or self.sock is None
                    or (safety is not None and not safety.is_set())):
                return False
            self._outstanding += 1
            motion = self._motion_generation if re.match(r"[xyzVv][=+-]", cmd) else None
            self._queue.put((cmd, safety, self.sock, on_sent, sent_event, self._generation, motion))
        return True

    def cancel_motion(self):
        """撤销旧流程的排队运动和重试，不影响灯和滚子开关。"""
        with self._ack:
            self._motion_generation += 1
            self._ack.notify_all()

    def revoke_guard(self, safety):
        """纯 Python 失效 hook：只拿发送锁撤销 guard，不回调、不操作 Tk。"""
        with self._ack:
            safety.clear()
            self._ack.notify_all()

    def cancel_guarded_motion(self, safety, sent_event, expected_sock):
        """仅停止本流程绑定的 PLC；不清通用队列，不触碰重连后的新 socket。"""
        sent = False
        error = None
        with self._ack:
            safety.clear()
            self._ack.notify_all()
            if (expected_sock is not None and self.connected
                    and self.sock is expected_sock and sent_event.is_set()):
                try:
                    expected_sock.sendall(command_frame(CMD_ESTOP))
                    sent = True
                except OSError as e:
                    error = e
        # 回调必须在发送锁外；尤其不能引入 sender -> ScanClient 锁顺序。
        if sent:
            self.on_sent(CMD_ESTOP)
        elif error is not None:
            self.on_state_change(False, f"维护急停发送失败: {error}")
            self.disconnect(expected_sock=expected_sock)

    def send_urgent(self, cmd: str):
        """急停指令：清空队列、立即发送，绕过 50ms 间隔"""
        try:
            with self._ack:
                # 同时作废已出队但尚未发送、以及正在等 OK 的指令。
                self._generation += 1
                self._ack.notify_all()
                while True:
                    try:
                        self._queue.get_nowait()
                        self._outstanding -= 1
                    except queue.Empty:
                        break
                sock = self.sock if self.connected else None
                if sock is not None:
                    sock.sendall(command_frame(cmd))
            if sock is None:
                self.on_state_change(False, f"未连接，急停指令未发送: {cmd}")
                return
            self.on_sent(cmd)
        except OSError as e:
            self.on_state_change(False, f"急停发送失败: {e}")
            self.disconnect(expected_sock=sock)

    def _record_reply(self, response, sock, received_at):
        # 直接唤醒发送线程，不等待 Tk。只收本次发送后、原连接上的首条回复。
        with self._ack:
            if (self.connected and sock is self.sock and self._waiting_since is not None
                    and received_at >= self._waiting_since and self._reply is None):
                self._reply = response
                self._ack.notify_all()
        if self.on_response is not None:
            self.on_response(response, sock)

    def _send_one(self, cmd, safety, sock, callback, sent_event, generation, motion):
        def cancelled():
            return (not self.connected or self.sock is not sock or generation != self._generation
                    or (motion is not None and motion != self._motion_generation)
                    or (safety is not None and not safety.is_set()))

        # 编码器维护有独立的发送时间、停稳及取消协议，不跨阶段重复发运动。
        retry = sent_event is None and self.RETRYABLE.fullmatch(cmd) is not None
        frame = command_frame(cmd)
        first = True
        rejected = None
        while True:
            with self._ack:
                if cancelled():
                    return
                if first:
                    self._reply = None
                    self._waiting_since = time.monotonic()
                    if sent_event is not None:
                        sent_event.set()
                elif self._reply is not None:
                    # 超时后、重发前刚好收到确认，也不能再发一次。
                    break
                sock.sendall(frame)
                sent_at = time.monotonic()
            if first and callback is not None:
                callback(sent_at)
            self.on_sent(cmd)
            with self._ack:
                if self._ack.wait_for(lambda: self._reply is not None or cancelled(),
                                      timeout=self.ACK_TIMEOUT) or not retry:
                    break
            first = False
            if self.on_response is not None:
                self.on_response(f"等待 OK 超时，准备重发 {cmd}", sock)
        with self._ack:
            if not cancelled() and motion is not None and self._reply and self._reply != "OK":
                # 明确拒绝不是丢包；例如 V 被拒绝时不得继续下发排队的 x。
                self._motion_generation += 1
                rejected = self._reply
        if rejected and self.on_motion_error is not None:
            self.on_motion_error(cmd, rejected, sock)
        # 最小间隔从实际发送算起，而非从收到 OK 算起。
        time.sleep(max(0, MIN_INTERVAL - (time.monotonic() - sent_at)))

    def _send_loop(self):
        while True:
            item = self._queue.get()
            try:
                self._send_one(*item)
            except OSError as e:
                self.on_state_change(False, f"发送失败: {e}")
                self.disconnect(expected_sock=item[2])
            finally:
                with self._lock:
                    self._waiting_since = None
                    self._outstanding -= 1

    def _recv_loop(self, sock):
        """接收时间和 socket 一起交付，避免旧连接/排队的 POS 确认新运动。"""
        buffer = ""
        buffer_received_at = None
        while True:
            with self._lock:
                if self.sock is not sock or not self.connected:
                    return
            try:
                data = sock.recv(4096)
                received_at = time.monotonic()
                if not data:  # 对端关闭
                    self.disconnect(expected_sock=sock)
                    return
                if not buffer:
                    buffer_received_at = received_at
                previous_length = len(buffer)
                buffer += data.decode("ascii", errors="replace")
                # POS 无结束符，命令回报以换行结束；混合到达时按先后逐个取出。
                while True:
                    pos_match = STATUS_PATTERN.search(buffer)
                    reply_match = COMMAND_REPLY_PATTERN.search(buffer)
                    if pos_match is None and reply_match is None:
                        break
                    use_pos = (pos_match is not None and
                               (reply_match is None or pos_match.start() < reply_match.start()))
                    m = pos_match if use_pos else reply_match
                    frame_received_at = (received_at if m.start() >= previous_length
                                         else buffer_received_at)
                    if use_pos:
                        self.on_receive(m.group(0), sock, frame_received_at)
                    else:
                        self._record_reply(m.group(1), sock, frame_received_at)
                    buffer = buffer[m.end():]
                    previous_length = max(0, previous_length - m.end())
                    buffer_received_at = received_at
                # 不让上一帧单独到达的换行影响下一个分包回报的接收时间。
                buffer = buffer.lstrip("\r\n")
                if not previous_length:
                    buffer_received_at = received_at
                # 防止异常数据无限堆积
                if len(buffer) > 4096:
                    buffer = buffer[-1024:]
            except socket.timeout:
                continue
            except OSError:
                self.disconnect(expected_sock=sock)
                return


# ---------- 扫描服务器连接 ----------

class ScanClient:
    """主动/被动连接共用一个命令和事件通道，先接管成功的 socket 胜出。"""

    def __init__(self, on_state_change, on_ready, on_response, can_start_job=None,
                 on_channel_state=None, on_channel_invalidated=None):
        self.sock = None
        self.connected = False
        self.ready = False
        self.on_state_change = on_state_change  # func(bool, str)
        self.on_ready = on_ready                # func() 收到就绪帧
        self.on_response = on_response          # func(str) 收到一行回复
        # channel 回调在通道锁内调用，只能写 Python 队列/同步撤销 guard，不能操作 Tk。
        self.on_channel_response = None         # 可选 func(str, socket)
        self.on_channel_state = on_channel_state  # 可选 func(bool, str, socket)
        self.on_channel_invalidated = on_channel_invalidated  # 可选 func(socket)
        self.can_start_job = can_start_job or (lambda: True)  # 接收线程调用，不能操作 Tk
        self._lock = threading.Lock()
        self._connecting = None                 # 尚未接管的主动连接
        self._listener = None
        self._listener_thread = None
        self._accepting = True                  # 手动断开时暂停接管反向连接
        self._closed = False

    @staticmethod
    def _close_socket(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def start_listener(self, host: str, port: int) -> bool:
        """启动反向连接监听；绑定失败抛出 OSError，不影响现有连接。"""
        with self._lock:
            if self._closed:
                return False
            if self._listener is not None:
                return True
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.bind((host, port))
                listener.listen(4)
                listener.settimeout(0.2)
            except OSError:
                self._close_socket(listener)
                raise
            self._listener = listener
            self._listener_thread = threading.Thread(
                target=self._accept_loop, args=(listener,), daemon=True)
            self._listener_thread.start()
        return True

    def _accept_loop(self, listener):
        while True:
            with self._lock:
                if self._listener is not listener:
                    return
            try:
                sock, address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._adopt_socket(sock, f"反向连接 {address[0]}:{address[1]}",
                              listener=listener)

    def connect(self, host: str, port: int) -> bool:
        with self._lock:
            if self._closed:
                return False
            # 用户点击“连接”恢复反向接管；主动尝试失败也保持监听可用。
            self._accepting = True
            if self.sock is not None:
                return True  # 已有连接时连临时 socket 都不创建
            if self._connecting is not None:
                return False
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._connecting = sock
        try:
            sock.settimeout(3)
            sock.connect((host, port))
        except OSError as e:
            with self._lock:
                owned = self._connecting is sock
                if owned:
                    self._connecting = None
                self._close_socket(sock)
            # incoming 胜出或已关闭时，不能发出误导的断开回调。
            if owned:
                self.on_state_change(False, f"扫描服务器连接失败: {e}")
            return False
        return self._adopt_socket(sock, f"已连接 {host}:{port}")

    def _adopt_socket(self, sock, description, listener=None):
        with self._lock:
            valid = (self._connecting is sock if listener is None
                     else self._listener is listener and self._accepting)
            if self._closed or self.sock is not None or not valid:
                self._close_socket(sock)
                return False
            pending, self._connecting = self._connecting, None
            if pending is not sock:
                self._close_socket(pending)
            self.sock = sock
            self.connected = True
            self.ready = False
            try:
                sock.settimeout(0.5)
                # 安装后主动发 HELLO，不等待 READY；锁保证它是首个发送帧。
                sock.sendall(b"HELLO PLC\r\n")
            except OSError:
                self.sock = None
                self.connected = False
                self._close_socket(sock)
                return False
            if self.on_channel_state is not None:
                # 成功边界先入 UI 队列，再允许断开/新连接或启动 recv。
                self.on_channel_state(True, f"扫描服务器{description}", sock)
        if self.on_channel_state is None:
            self.on_state_change(True, f"扫描服务器{description}")
        threading.Thread(target=self._recv_loop, args=(sock,), daemon=True).start()
        return True

    def stop_listener(self):
        with self._lock:
            listener, self._listener = self._listener, None
            self._close_socket(listener)

    def disconnect(self):
        """手动断开并暂停反向接管，直到 connect() 恢复；recv 失败不走此处。"""
        with self._lock:
            self._accepting = False
            pending, self._connecting = self._connecting, None
            self._close_socket(pending)
            sock = self.sock
        if sock is not None:
            self._disconnect_socket(sock)

    def close(self):
        """退出时关闭监听、连接和仍在尝试的主动连接；不可重新启动。"""
        with self._lock:
            self._closed = True
        self.stop_listener()
        self.disconnect()

    def _disconnect_socket(self, sock, message="扫描服务器已断开"):
        with self._lock:
            # 旧 recv/send 线程只可清理自己的连接，不能碰新连接。
            if self.sock is not sock:
                return
            if self.on_channel_invalidated is not None:
                # 线性化点：先在 sender 锁内撤销 guard，再释放预约所属通道。
                # 唯一跨锁方向为 ScanClient -> sender；发送线程不能反取通道锁。
                self.on_channel_invalidated(sock)
            self.sock = None
            self.connected = False
            self.ready = False
            self._close_socket(sock)
            if self.on_channel_state is not None:
                self.on_channel_state(False, message, sock)
        if self.on_channel_state is None:
            self.on_state_change(False, message)

    def send(self, data: str):
        """发送原始命令（调用方自行带 \r\n）。"""
        with self._lock:
            sock = self.sock
        if sock is None:
            self.on_state_change(False, "扫描服务器未连接，命令未发送")
            return False
        return self._send_on_socket(sock, data)

    def _send_on_socket(self, sock, data):
        try:
            with self._lock:
                if self.sock is not sock:
                    return False
                # 与 UI 命令串行发送，PING 回包不可串到新连接上。
                sock.sendall(data.encode("ascii"))
            return True
        except OSError as e:
            self._disconnect_socket(sock, f"扫描服务器发送失败: {e}")
            return False

    def _recv_loop(self, sock):
        buffer = ""
        try:
            while True:
                with self._lock:
                    if self.sock is not sock:
                        return
                try:
                    data = sock.recv(4096)
                except socket.timeout:
                    continue
                if not data:
                    return
                buffer += data.decode("ascii", errors="replace")
                # 完整行才派发；半行留在此连接自己的 buffer 中。
                while "\n" in buffer:
                    line, _, buffer = buffer.partition("\n")
                    line = line.rstrip("\r")
                    with self._lock:
                        if self.sock is not sock:
                            return
                    if line == "OK HELLO PLC":
                        continue
                    if line == "PING" or line.startswith("PING "):
                        ping = re.fullmatch(r"PING TOKEN=([0-9]+)", line)
                        if (ping and any(c != "0" for c in ping[1])
                                and self.can_start_job()):
                            if not self._send_on_socket(sock, f"PONG TOKEN={ping[1]}\r\n"):
                                return
                        continue  # 包括非法 PING，都不进入任务事件
                    if line == "PONG" or line.startswith("PONG "):
                        continue
                    if line == SCAN_READY:
                        with self._lock:
                            if self.sock is not sock:
                                return
                            notify = not self.ready
                            self.ready = True
                        if notify:
                            self.on_ready()
                    if line.strip():
                        if self.on_channel_response is not None:
                            with self._lock:
                                if self.sock is not sock:
                                    return
                                # 与失效边界按同一把锁排序；已完整收到的行先于 EOF 标记。
                                self.on_channel_response(line, sock)
                        else:
                            self.on_response(line)
        except OSError:
            pass
        finally:
            self._disconnect_socket(sock)


# ---------- 主窗口 ----------

class MainWindow(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("设备远程控制")
        self.tk.call("tk", "scaling", UI_SCALE)
        self.geometry(f"{WIN_SIZE[0] * UI_SCALE:.0f}x{WIN_SIZE[1] * UI_SCALE:.0f}")

        # 接收线程只写 Python 队列；所有 Tk 操作均由主线程轮询执行。
        self._ui_queue = queue.Queue()
        self._closing = False
        self._reset_workflow = None
        self._reset_safety = None
        self._reset_gate = threading.Event()
        self._reset_channel_guard = None  # 不可变 (MFC socket, safety Event)，通道锁内发布
        self._scan_event_channel = None    # 仅由主线程按有序连接边界更新
        self._reset_motion_sent = None
        self._encoder_token = 0
        self._reset_widget_states = []
        self._maintenance_pending = set()
        self._plc_status_socket = None
        self._connecting_clients = set()

        # 位置/开关状态以设备周期性上报的状态帧为准
        self.positions = {axis: 0.0 for axis in AXIS_LIMITS}
        self.uv_on = False
        self._uv_pending = None  # 等待 PLC 状态确认的灯状态（D 是切换命令）
        self._uv_deferred = None
        self.roller_on = False
        self.flash_on = False  # 闪喷状态，以服务器回送的 AFTER 为准
        self._timed_flash_channel = None
        self._timed_flash_after = None
        self._timed_flash_reply_after = None
        self._timed_flash_done = None
        self._timed_flash_stopping = False
        # 手动压墨循环：成功发送一次压墨命令后，在 2 倍压墨时长后再次发送
        self._press_ink_repeat_enabled = False
        self._press_ink_repeat_after = None

        # 运动中的等待目标 {轴: 目标位置}，某轴非空时只锁定该轴的控件
        self._pending = {}
        # 自动流程中各轴"到位超时重发指令"的定时器 {轴: after_id}
        self._retry_timers = {}
        # 每轴独立的运动控件 + 自动循环控件（设备控制 UV/滚子 不参与锁定）
        self.axis_widgets = {axis: [] for axis in AXIS_LIMITS}
        self.auto_widgets = []
        # X 轴自动循环状态
        self._auto_active = False
        # 暂停只阻止下一动作，不中断已经发出的运动或正在进行的等待。
        self._workflow_paused = False
        self._prehome_pending_start = False
        self._auto_mode = None       # 当前任务来源: "manual" / "server"
        self._auto_remaining = 0   # 本组内剩余循环次数
        self._inner_total = 0      # 每组内循环次数
        self._outer_remaining = 0  # 大循环剩余次数
        self._y_start = 0.0        # 内循环开始时的 Y 位置（大循环间要回到这里）
        self._job_current_layer = 0
        self._job_total_layers = 0
        # 已从事件队列正式消费、当前正在执行 PASS 的层号。
        # 与 _job_current_layer 分开，后者可能被提前到达的 LAYER_START 更新。
        self._active_layer = 0
        self._pass_preview = self._pass_preview_applied = None
        self._preview_y_guard = None
        self._layer_listening = False
        self._pass_current = 0
        self._pass_total = 0
        self._auto_leg = "end"     # 当前段: "end"/"home"/"ystep"/"yback"
        self._auto_ystep = 10.0    # 循环间 Y 轴负向步进量
        self._uv_dist = UV_OFFSET_DEFAULT      # UV 灯开灯的 X 位置（水平偏移）
        self._server_zero_received = False
        # 打印中维护闪喷：X 到达终点累计计数（不管 Y step / 大循环，一直累加）
        self._flash_count = 0      # X 到达终点累计次数
        self._flash_interval = FLASH_INTERVAL_DEFAULT
        self._flash_pausing = False   # 是否处于闪喷暂停中
        self._server_stop_after = None  # PASS 到达 X 终点后的等待定时器
        self._auto_eta = 0.0          # 本次自动循环预计完成时间 (s)
        self.eta_var = tk.StringVar(value="")  # 预计完成时间显示
        self.auto_count_var = tk.StringVar(
            value="闪喷计数: 0")

        self.sender = TcpSender(
            on_sent=self._on_sent,
            on_state_change=self._on_state_change,
            on_receive=self._on_status,
            on_response=self._on_plc_response,
            on_motion_error=self._on_plc_motion_error,
        )

        self.scan = ScanClient(
            on_state_change=self._on_scan_state,
            on_ready=self._on_scan_ready,
            on_response=self._on_scan_response,
            can_start_job=lambda: not self._reset_gate.is_set(),
            on_channel_state=self._on_scan_state,
            on_channel_invalidated=self._invalidate_reset_channel,
        )

        self.scan.on_channel_response = self._on_scan_response

        # socket EVENT 主动事件队列（服务器广播，保留最近 N 条）
        self.event_queue = deque(maxlen=200)

        # 左右两列布局：左侧连接/服务/设备/日志，右侧轴控制（加宽减高）
        # 列宽分别由 COL_WIDTHS 控制（minsize，逻辑像素），窗口拉宽时多余宽度给左列
        main = ttk.Frame(self)
        main.pack(fill="both", expand=True)
        main.grid_rowconfigure(0, weight=1)
        main.grid_columnconfigure(0, weight=1, minsize=int(COL_WIDTHS[0]))
        main.grid_columnconfigure(1, weight=0, minsize=int(COL_WIDTHS[1]))
        left_col = ttk.Frame(main)
        left_col.grid(row=0, column=0, sticky="nsew")
        right_col = ttk.Frame(main)
        right_col.grid(row=0, column=1, sticky="nsew")

        self._build_connection_frame(left_col)
        self._build_device_frame(left_col)
        self._build_log_frame(left_col)
        self._build_axis_frame(right_col)
        self._build_event_frame(right_col)
        self._build_status_bar()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(20, self._drain_ui_queue)

        # UI 和回调目标就绪后启动监听；主动连接仍按原方式保留。
        try:
            self.scan.start_listener(SCAN_LISTEN_HOST, SCAN_LISTEN_PORT)
        except OSError as e:
            self._append_log(
                f"[扫描] 反向监听启动失败 {SCAN_LISTEN_HOST}:{SCAN_LISTEN_PORT}: {e}\n")

        # 启动后自动连接设备与扫描服务器
        self.after(300, self._auto_connect)

        # 后台 HTTP 进度查询 API（不占 UI 线程）
        self.after(100, self._start_http_api)

    def _post_ui(self, callback, *args):
        if not self._closing:
            self._ui_queue.put((callback, args))

    def _drain_ui_queue(self):
        if self._closing:
            return
        try:
            for _ in range(500):
                if self._closing:
                    break
                try:
                    callback, args = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                callback(*args)
        finally:
            # 单个回调异常仍由 Tk 报告，但不能永久停止其他网络/UI 回调。
            if not self._closing:
                self.after(20, self._drain_ui_queue)

    def _auto_connect(self):
        self._connect_plc()
        self._connect_mfc()

    # ---------- UI 构建 ----------

    def _build_connection_frame(self, parent):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", padx=8, pady=6)

        for attr, label, command in (
            ("connect_btn", "PLC控制器", self._connect_plc),
            ("scan_btn", "MFC上位机", self._connect_mfc),
        ):
            button = tk.Button(frame, text=label, command=command, width=14,
                               fg="white", activeforeground="white")
            self._set_connection_color(button, False)
            button.pack(side="left", padx=(0, 6), pady=2)
            setattr(self, attr, button)

    @staticmethod
    def _set_connection_color(button, connected):
        color = "#15803d" if connected else "#b91c1c"
        button.config(bg=color, activebackground=color)

    def _build_axis_frame(self, parent):
        frame = ttk.LabelFrame(parent, text="轴控制（位置来自设备周期性上报）")
        self._axis_frame = frame
        frame.pack(fill="x", padx=8, pady=4, anchor="n")

        # 共享点动步长：不可手动输入，通过单选按钮切换（选项来自 config.toml）
        step_bar = ttk.Frame(frame)
        step_bar.grid(row=0, column=0, columnspan=7, sticky="w", pady=2)
        ttk.Label(step_bar, text="点动步长:").pack(side="left", padx=4)
        self.step_var = tk.StringVar(value=fmt_pos(JOG_STEPS[0]))
        for v in JOG_STEPS:
            tk.Radiobutton(step_bar, text=str(v), variable=self.step_var, value=str(v),
                           indicatoron=False, width=4,
                           selectcolor="#2e86de",        # 选中时底色（蓝色突出）
                           activebackground="#9ec7f0",   # 悬停底色
                           font=("", 10, "bold")).pack(side="left", padx=2)

        # 表头
        for col, text in enumerate(["轴", "当前位置", "目标位置", "", "点动", "", "行程范围"]):
            ttk.Label(frame, text=text).grid(row=1, column=col, padx=4, pady=2)

        self.pos_labels = {}
        self.target_vars = {}

        for row, axis in enumerate(AXIS_LIMITS, start=2):
            ttk.Label(frame, text=axis, font=("", 10, "bold")).grid(row=row, column=0, padx=4)

            lbl = ttk.Label(frame, text="0", width=10, anchor="center", relief="groove")
            lbl.grid(row=row, column=1, padx=4)
            self.pos_labels[axis] = lbl

            self.target_vars[axis] = tk.StringVar(value="0")
            ttk.Entry(frame, textvariable=self.target_vars[axis], width=8).grid(row=row, column=2, padx=2)
            move_btn = ttk.Button(frame, text="移动", width=6,
                                  command=lambda a=axis: self._move_absolute(a))
            move_btn.grid(row=row, column=3, padx=4)
            self.axis_widgets[axis].append(move_btn)

            jog_minus = ttk.Button(frame, text=JOG_LABELS[axis][0], width=6,
                                   command=lambda a=axis: self._jog(a, -1))
            jog_plus = ttk.Button(frame, text=JOG_LABELS[axis][1], width=6,
                                  command=lambda a=axis: self._jog(a, 1))
            if axis == "X":
                # X 轴点动先显示"左"再"右"（与视觉方向一致）
                jog_plus.grid(row=row, column=4, padx=2)
                jog_minus.grid(row=row, column=5, padx=2)
            else:
                jog_minus.grid(row=row, column=4, padx=2)
                jog_plus.grid(row=row, column=5, padx=2)
            self.axis_widgets[axis] += [jog_minus, jog_plus]

            lo, hi = AXIS_LIMITS[axis]
            ttk.Label(frame, text=f"[{fmt_pos(lo)}, {fmt_pos(hi)}]",
                      foreground="gray").grid(row=row, column=6, padx=6)

        reset_row = ttk.Frame(frame)
        reset_row.grid(row=5, column=0, columnspan=7, sticky="w", pady=2)
        self.encoder_reset_btn = ttk.Button(
            reset_row, text="重置编码", command=self._start_encoder_reset)
        self.encoder_reset_btn.pack(side="left", padx=4)
        self.axis_widgets["X"].append(self.encoder_reset_btn)

        # 快捷位置按钮（X / Z 各一行）
        quick_x = ttk.Frame(frame)
        quick_x.grid(row=6, column=0, columnspan=7, sticky="w", pady=2)
        ttk.Label(quick_x, text="X 轴预设:").pack(side="left", padx=4)
        for text, target in [(f"零点位置 ({fmt_pos(X_ZERO)})", X_ZERO),
                             (f"起始位置 ({fmt_pos(X_HOME)})", X_HOME),
                             (f"终点位置 ({fmt_pos(X_END)})", X_END)]:
            b = ttk.Button(quick_x, text=text, width=14,
                           command=lambda t=target: self._move_to("X", t))
            b.pack(side="left", padx=4)
            self.axis_widgets["X"].append(b)

        quick_z = ttk.Frame(frame)
        quick_z.grid(row=7, column=0, columnspan=7, sticky="w", pady=2)
        ttk.Label(quick_z, text="Z 轴预设:").pack(side="left", padx=4)
        for text, target in [(f"打印高度 ({fmt_pos(PRINT_Z)})", PRINT_Z),
                             ("A4纸(123.5)", 123.5),
                             (f"压墨高度 ({fmt_pos(PRESS_INK_Z_PRESET)})",
                              PRESS_INK_Z_PRESET)]:
            b = ttk.Button(quick_z, text=text, width=14,
                           command=lambda t=target: self._move_to("Z", t))
            b.pack(side="left", padx=4)
            self.axis_widgets["Z"].append(b)

        # 服务器事件驱动流程的计数显示。
        self.cycle_info_var = tk.StringVar(value="")
        self.eta_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.auto_count_var,
                  foreground="#1565c0").grid(row=8, column=0, columnspan=7, pady=8)

        self.last_report_var = tk.StringVar(value="等待设备上报...")
        ttk.Label(frame, textvariable=self.last_report_var,
                  foreground="gray").grid(row=9, column=0, columnspan=7, pady=6)

    def _build_event_frame(self, parent):
        """socket EVENT 主动事件队列显示区域（轴控制下方）"""
        frame = ttk.LabelFrame(parent, text="事件队列 (EVENT)")
        frame.pack(fill="both", expand=True, padx=8, pady=4)

        head = ttk.Frame(frame)
        head.pack(fill="x", padx=4, pady=2)
        self.event_count_var = tk.StringVar(value="0 条")
        ttk.Label(head, text="服务器主动事件（最新在底）：").pack(side="left")
        ttk.Label(head, textvariable=self.event_count_var,
                  foreground="gray").pack(side="left", padx=6)
        self.job_progress_var = tk.StringVar(value="打印进度: 0/0")
        ttk.Label(head, textvariable=self.job_progress_var,
                  foreground="#1565c0").pack(side="left", padx=(12, 0))
        self.pass_progress_var = tk.StringVar(value="PASS进度: 0/0")
        ttk.Label(head, textvariable=self.pass_progress_var,
                  foreground="#7b1fa2").pack(side="left", padx=(12, 0))
        ttk.Button(head, text="停止", width=6,
                   command=self._emergency_stop).pack(side="right")
        self.pause_btn = ttk.Button(
            head, text="暂停", width=6, command=self._toggle_workflow_pause)
        self.pause_btn.pack(side="right", padx=(0, 4))

        self.event_list = tk.Listbox(frame, height=8, font=("Consolas", 9),
                                     exportselection=False)
        self.event_list.pack(fill="both", expand=True, padx=4, pady=4)

    def _clear_event_queue(self):
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")

    def _remove_event(self, fragment: str):
        """从事件队列中移除包含指定片段的条目并刷新显示"""
        before = len(self.event_queue)
        self.event_queue = deque(
            (ts, ev) for ts, ev in self.event_queue if fragment not in ev)
        removed = before - len(self.event_queue)
        if removed:
            self.event_list.delete(0, "end")
            for ts, ev in self.event_queue:
                self.event_list.insert("end", f"[{ts}] {ev}")
            self.event_list.see("end")
            self.event_count_var.set(f"{len(self.event_queue)} 条")

    def _enqueue_event(self, line: str):
        """把服务器主动 EVENT 压入队列并刷新显示"""
        stamp = time.strftime("%H:%M:%S")
        self.event_queue.append((stamp, line))
        self.event_list.delete(0, "end")
        for ts, ev in self.event_queue:
            self.event_list.insert("end", f"[{ts}] {ev}")
        self.event_list.see("end")
        self.event_count_var.set(f"{len(self.event_queue)} 条")

    def _build_device_frame(self, parent):
        frame = ttk.LabelFrame(parent, text="设备控制")
        self._device_frame = frame
        frame.pack(fill="x", padx=8, pady=4)

        row1 = ttk.Frame(frame)
        row1.pack(fill="x")

        self.uv_btn = ttk.Button(row1, text="UV 灯: 关", width=16, command=self._toggle_uv)
        self.uv_btn.pack(side="left", padx=16, pady=8)

        self.roller_btn = ttk.Button(row1, text="滚子: 停止", width=16, command=self._toggle_roller)
        self.roller_btn.pack(side="left", padx=16, pady=8)

        # 急停按钮始终可用（用 tk.Button 以便着色）
        self.estop_btn = tk.Button(row1, text="急停", width=10,
                                   bg="#d32f2f", fg="white",
                                   font=("", 11, "bold"),
                                   command=self._emergency_stop)
        self.estop_btn.pack(side="left", padx=16, pady=8)

        flash_row = ttk.Frame(frame)
        flash_row.pack(fill="x")
        self.flash_btn = ttk.Button(flash_row, text="持续闪喷: 关", width=16,
                                    command=self._toggle_manual_flash)
        self.flash_btn.pack(side="left", padx=12, pady=4)
        ttk.Button(flash_row, text="闪喷 2 秒", width=14,
                   command=self._start_timed_flash).pack(side="left", padx=4, pady=4)

        row1b = ttk.Frame(frame)
        row1b.pack(fill="x")
        self.press_ink_btn = ttk.Button(row1b, text="压墨", width=12,
                                        command=self._send_press_ink)
        self.press_ink_btn.pack(side="left", padx=(12, 4), pady=8)
        # 压墨时长预设：类似点动步长的单选按钮（选项来自 config.toml）
        ttk.Label(row1b, text="时长:").pack(side="left", padx=4, pady=8)
        self.press_ink_time_var = tk.StringVar(value=fmt_pos(PRESS_INK_DURATIONS[0]))
        self.press_ink_seconds = float(self.press_ink_time_var.get())
        for v in PRESS_INK_DURATIONS:
            tk.Radiobutton(row1b, text=f"{fmt_pos(v)}s", variable=self.press_ink_time_var,
                           value=fmt_pos(v), indicatoron=False, width=3,
                           command=self._select_press_ink_time,
                           selectcolor="#2e86de",        # 选中时底色（蓝色突出）
                           activebackground="#9ec7f0",   # 悬停底色
                           font=("", 10, "bold")).pack(side="left", padx=2, pady=8)
        self.press_ink_repeat_btn = tk.Button(
            row1b, text="循环压墨: 关", width=12,
            command=self._toggle_press_ink_repeat,
            bg="#f0f0f0", activebackground="#d9d9d9",
            font=("", 10, "bold"))
        self.press_ink_repeat_btn.pack(side="left", padx=(10, 4), pady=8)

        row2 = ttk.Frame(frame)
        row2.pack(fill="x")
        ttk.Label(row2, text="UV灯水平距离 (mm):").pack(side="left", padx=(16, 2), pady=4)
        self.uv_dist_var = tk.StringVar(value=fmt_pos(UV_OFFSET_DEFAULT))
        ttk.Entry(row2, textvariable=self.uv_dist_var, width=8).pack(side="left", padx=2)
        # 自动UV灯: 去程到阈值开灯，终点保持，回程越过同一阈值后关灯
        self.auto_uv_outbound_var = tk.BooleanVar(value=False)
        self.auto_uv_return_var = tk.BooleanVar(value=False)
        for label, choice in (("去程开 UV", self.auto_uv_outbound_var),
                              ("回程开 UV", self.auto_uv_return_var)):
            ttk.Checkbutton(row2, text=label, variable=choice,
                            command=self._auto_uv_toggled).pack(side="left", padx=8)

        # 打印中维护闪喷：自动循环中 X 到达终点累计计数，达间隔时暂停闪喷
        row3 = ttk.Frame(frame)
        row3.pack(fill="x")
        self.flash_maintain_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row3, text="打印中维护闪喷", variable=self.flash_maintain_var
                        ).pack(side="left", padx=(16, 2), pady=4)

        # 自定义指令：用户输入原始指令发送到设备或扫描服务器
        row4 = ttk.Frame(frame)
        row4.pack(fill="x")
        ttk.Label(row4, text="自定义指令:").pack(side="left", padx=(16, 2), pady=4)
        self.custom_cmd_var = tk.StringVar()
        cmd_entry = ttk.Entry(row4, textvariable=self.custom_cmd_var, width=20)
        cmd_entry.pack(side="left", padx=2)
        cmd_entry.bind("<Return>", lambda e: self._send_custom_cmd())
        self.custom_target_var = tk.StringVar(value="设备")
        ttk.Combobox(row4, textvariable=self.custom_target_var,
                     values=["设备", "扫描服务器"], width=8,
                     state="readonly").pack(side="left", padx=2)
        ttk.Button(row4, text="发送", width=6,
                   command=self._send_custom_cmd).pack(side="left", padx=4)

    def _build_log_frame(self, parent):
        from tkinter import scrolledtext
        frame = ttk.LabelFrame(parent, text="指令日志")
        frame.pack(fill="both", expand=True, padx=8, pady=4)

        self.log_text = scrolledtext.ScrolledText(frame, state="disabled",
                                                  font=("Consolas", 10), height=8)
        self.log_text.pack(fill="both", expand=True, padx=4, pady=4)
        ttk.Button(frame, text="清空日志", command=self._clear_log).pack(anchor="e", padx=4, pady=2)

    def _build_status_bar(self):
        self.status_var = tk.StringVar(value="未连接")
        ttk.Label(self, textvariable=self.status_var, anchor="w",
                  relief="sunken").pack(fill="x", side="bottom")

    # ---------- 连接 ----------

    def _connect_in_background(self, client, host, port):
        if client in self._connecting_clients:
            return
        self._connecting_clients.add(client)

        def connect():
            try:
                client.connect(host, port)
            finally:
                self._post_ui(self._connecting_clients.discard, client)

        threading.Thread(target=connect, daemon=True).start()

    def _connect_plc(self):
        if not self.sender.connected:
            self._connect_in_background(self.sender, DEVICE_HOST, DEVICE_PORT)

    def _connect_mfc(self):
        if not self.scan.connected:
            self._connect_in_background(self.scan, SCAN_SERVER_HOST, SCAN_SERVER_PORT)

    # ---------- 扫描服务器回调 ----------

    def _on_scan_state(self, connected: bool, msg: str, channel=None):
        def update():
            lost_channel = not connected and channel is not None and channel is self._scan_event_channel
            if channel is not None:
                if connected:
                    self._scan_event_channel = channel
                elif self._scan_event_channel is channel:
                    self._scan_event_channel = None
                # 晚到的旧 False 不得抹掉已消费的新 True。
            # 展示取实时网络状态；打印事件归属则取上述主线程有序会话。
            current_connected = self.scan.connected
            if self._pass_preview_applied is not None and self.scan.sock is not self._pass_preview_applied[0]:
                self._abort_pass_preview("MFC 连接切换，无法确认已预移的 PASS")
            elif lost_channel and self._auto_active and self._auto_mode == "server":
                self._abort_pass_preview("MFC 已断开，取消排队运动和指令重试")
            elif self._pass_preview is not None and self.scan.sock is not self._pass_preview[0]:
                self._pass_preview = None
            if (getattr(self, "_reset_workflow", None) is not None
                    and self._encoder_active() and not self._reset_ready()):
                self._abort_encoder_reset("MFC 连接断开/切换")
            self._set_connection_color(self.scan_btn, current_connected)
            if not current_connected:
                self._maintenance_pending.discard("FLASH")
            if (self._timed_flash_channel is not None and
                    (not current_connected or self.scan.sock is not self._timed_flash_channel)):
                self._finish_timed_flash(False, "连接中断，无法确认闪喷已关闭，请检查 MFC 状态")
            self._append_log(f"[扫描] {msg}\n")
            if not current_connected and (self._press_ink_repeat_enabled
                                  or self._press_ink_repeat_after is not None):
                self._set_press_ink_repeat(False)
                self._append_log("[压墨] 扫描服务器已断开，循环压墨已关闭\n")
        self._post_ui(update)

    def _on_scan_ready(self):
        def update():
            if not self.scan.connected or not self.scan.ready:
                return  # 忽略已断开的旧通道延迟到达的UI回调。
            self._append_log("[扫描] 收到就绪帧: NETSCAN_SERVER_READY\n")
        self._post_ui(update)

    def _toggle_manual_flash(self):
        if self._timed_flash_channel is not None or "FLASH" in self._maintenance_pending:
            return
        self._send_flash()

    def _start_timed_flash(self, on_done=None):
        """手动按钮和打印维护共用：确认开启、闪喷 2 秒、确认关闭。"""
        if (self._encoder_active() or (self._auto_active and on_done is None) or self.flash_on
                or self._timed_flash_channel is not None or "FLASH" in self._maintenance_pending):
            return False
        channel = self.scan.sock
        if channel is None:
            if on_done is None:
                messagebox.showwarning("提示", "扫描服务器未连接")
            return False
        if not self._send_flash(channel):
            return False
        self._timed_flash_channel = channel
        self._timed_flash_done = on_done
        self._wait_timed_flash_reply()
        return True

    def _wait_timed_flash_reply(self):
        self._timed_flash_reply_after = self.after(
            TIMED_FLASH_ACK_TIMEOUT_MS,
            lambda: self._finish_timed_flash(False, "MFC 闪喷确认超时，请检查 MFC 状态"))

    def _clear_timed_flash_timer(self, attr):
        timer = getattr(self, attr)
        if timer is not None:
            self.after_cancel(timer)
            setattr(self, attr, None)

    def _finish_timed_flash(self, success, reason=""):
        self._clear_timed_flash_timer("_timed_flash_after")
        self._clear_timed_flash_timer("_timed_flash_reply_after")
        self._timed_flash_channel = None
        self._timed_flash_stopping = False
        self._maintenance_pending.discard("FLASH")
        on_done, self._timed_flash_done = self._timed_flash_done, None
        if reason:
            self._append_log(f"[闪喷] {reason}\n")
        if on_done is not None:
            on_done(success, reason)

    def _stop_timed_flash(self):
        self._clear_timed_flash_timer("_timed_flash_after")
        channel = self._timed_flash_channel
        if channel is None:
            return
        if self.flash_on and self._send_flash(channel):
            self._timed_flash_stopping = True
            self._wait_timed_flash_reply()
        else:
            self._finish_timed_flash(False, "自动关闭发送失败，请检查 MFC 闪喷状态")

    def _send_flash(self, channel=None):
        """FLASH 是切换命令；指定通道时绝不向重连后的 socket 发送。"""
        if self._encoder_active() or (channel is None and self._timed_flash_channel is not None):
            return False
        if not self.scan.connected:
            if channel is None:
                messagebox.showwarning("提示", "扫描服务器未连接")
            return False
        command = f"{CMD_FLASH}\r\n"
        sent = (self.scan.send(command) if channel is None
                else self.scan._send_on_socket(channel, command))
        if sent:
            self._maintenance_pending.add("FLASH")
            self._append_log(f"[闪喷] 发送: {CMD_FLASH}\r\n")
        return sent

    def _select_press_ink_time(self):
        """切换压墨时长预设按钮，更新当前时长"""
        self.press_ink_seconds = float(self.press_ink_time_var.get())

    def _send_custom_cmd(self):
        """发送用户输入的自定义指令"""
        cmd = self.custom_cmd_var.get().strip()
        if not cmd:
            return
        if self._encoder_active():
            if cmd.lower() == CMD_ESTOP:
                self._emergency_stop()
            else:
                self._append_log("[重置编码] 维护期间拒绝自定义命令\n")
            return
        if any(word in cmd.upper() for word in ("ENCODER_RESET", "RESET_ENCODER")):
            self._append_log("[重置编码] 请使用重置编码按钮，不允许绕过维护协议\n")
            return
        if self.custom_target_var.get() == "扫描服务器":
            if not self.scan.connected:
                messagebox.showwarning("提示", "扫描服务器未连接")
                return
            if self.scan.send(f"{cmd}\r\n"):
                self._append_log(f"[自定义] 发送: {cmd}\r\n")
        else:
            if not self.sender.connected:
                messagebox.showwarning("提示", "设备未连接")
                return
            if cmd.lower() == CMD_ESTOP:
                self._emergency_stop()
                return
            self.sender.send_command(cmd)
            self._append_log(f"[自定义] 发送: {cmd}\r\n")

    def _set_press_ink_repeat(self, enabled: bool):
        """更新循环压墨状态；关闭时仅取消后续循环，不撤回已发送的命令。"""
        self._press_ink_repeat_enabled = enabled
        if not enabled and self._press_ink_repeat_after is not None:
            self.after_cancel(self._press_ink_repeat_after)
            self._press_ink_repeat_after = None
        self.press_ink_repeat_btn.config(
            text=f"循环压墨: {'开' if enabled else '关'}",
            bg="#2e86de" if enabled else "#f0f0f0",
            fg="white" if enabled else "black",
            activebackground="#9ec7f0" if enabled else "#d9d9d9")

    def _toggle_press_ink_repeat(self):
        if self._encoder_active():
            return
        enabled = not self._press_ink_repeat_enabled
        self._set_press_ink_repeat(enabled)
        if enabled:
            self._append_log("[压墨] 循环压墨已开启，点击压墨按钮后开始循环\n")
        else:
            self._append_log("[压墨] 循环压墨已关闭，不再发送后续压墨命令\n")

    def _schedule_press_ink_repeat(self, seconds: float):
        """从本次命令成功发送时计时，在 2 倍压墨时长后再次压墨。"""
        if self._press_ink_repeat_after is not None:
            self.after_cancel(self._press_ink_repeat_after)
            self._press_ink_repeat_after = None
        if not self._press_ink_repeat_enabled:
            return
        delay_seconds = 2 * seconds
        self._press_ink_repeat_after = self.after(
            int(round(delay_seconds * 1000)), self._repeat_press_ink)
        self._append_log(
            f"[压墨] 循环计时开始，{fmt_pos(delay_seconds)}s 后再次压墨\n")

    def _repeat_press_ink(self):
        self._press_ink_repeat_after = None
        if self._press_ink_repeat_enabled:
            self._send_press_ink(repeated=True)

    def _send_press_ink(self, repeated=False):
        """发送压墨命令；循环开启时，在成功发送后安排下一次压墨。"""
        if self._encoder_active():
            return
        if not self.scan.connected:
            if repeated:
                self._set_press_ink_repeat(False)
                self._append_log("[压墨] 扫描服务器未连接，循环压墨已关闭\n")
            else:
                messagebox.showwarning("提示", "扫描服务器未连接")
            return
        seconds = self.press_ink_seconds
        if self.scan.send(f"PRESS_INK {fmt_pos(seconds)}\r\n"):
            self._maintenance_pending.add("PRESS_INK")
            source = "循环" if repeated else "手动"
            self._append_log(f"[压墨] {source}发送: PRESS_INK {fmt_pos(seconds)}\r\n")
            self._schedule_press_ink_repeat(seconds)
        elif repeated:
            self._set_press_ink_repeat(False)
            self._append_log("[压墨] 循环命令发送失败，循环压墨已关闭\n")

    def _on_scan_response(self, line: str, channel=None):
        def update():
            if channel is not None and channel is not self._scan_event_channel:
                return
            # 正常打印事件按 UI 已消费的会话处理，即使此时网络端已经 EOF。
            # 编码器 ACK 则仍受下面的实时 _reset_ready/original socket 门禁约束。
            self._append_log(f"[扫描回复] {line}\n")
            if self._encoder_active() and not self._reset_ready():
                self._abort_encoder_reset("回复到达时连接已失效")
                return
            if self._reset_workflow is not None and self._reset_workflow.response(line):
                return
            if self._encoder_active() and line.strip().startswith("EVENT "):
                if (START_JOB_PATTERN.fullmatch(line.strip())
                        and self._reset_workflow.phase == "begin"):
                    # PING 可能先于本地 BEGIN 获得许可；未预约成功时让出打印。
                    self._abort_encoder_reset("预约前收到 START_JOB，取消未动维护并让出打印")
                else:
                    self._abort_encoder_reset("预约后/非 START_JOB 打印事件冲突，拒绝执行")
                    return
            preview = PASS_PREVIEW_PATTERN.fullmatch(line.strip())
            if preview:
                self._receive_pass_preview(channel, *(int(value) for value in preview.groups()))
                return
            if PASS_ARM_FAILED_PATTERN.fullmatch(line.strip()):
                if self._auto_active and self._auto_mode == "server":
                    self._abort_pass_preview("MFC 无法启动喷印，自动任务中止")
                return
            if line.strip().startswith("EVENT "):
                # 服务器主动事件：压入事件队列并显示
                self._enqueue_event(line.strip())
            m = START_JOB_PATTERN.fullmatch(line.strip())
            if m:
                # 服务器事件：启动服务器广播驱动的打印任务（独立逻辑）
                total_layers = int(m.group(1))
                self._append_log(
                    f"[扫描] 收到开始任务事件，总层数 {total_layers}，启动任务循环\n")
                self._start_job(total_layers)
                return
            m = PRINT_JOB_COMPLETED_PATTERN.fullmatch(line.strip())
            if m:
                total_layers = int(m.group(1))
                self._append_log(
                    f"[扫描] 收到打印完成事件，总层数 {total_layers}\n")
                if not (self._auto_active and self._auto_mode == "server"):
                    self._append_log(
                        "[自动] 当前没有服务器打印任务，忽略打印完成事件\n")
                    return
                if self._pass_preview_applied is not None:
                    self._abort_pass_preview("任务结束前，已预移的 Y 未收到匹配的 PASS_READY")
                    return
                self._remove_event(line.strip())
                self._complete_server_job()
                return
            m = LAYER_START_PATTERN.match(line.strip())
            if m:
                layer = int(m.group(1))
                self._append_log(f"[图层] LAYER_START LAYER={layer}\n")
                if (self._auto_active and self._auto_mode == "server"):
                    if self._pass_preview_applied is not None:
                        self._abort_pass_preview("切换图层前，已预移的 Y 未收到匹配的 PASS_READY")
                        return
                    self._pass_preview = None
                    # 新层事件优先级最高：丢弃上一层残留的 PASS_READY，
                    # 立即切换到当前层定位流程。
                    self._pending.clear()
                    self._cancel_all_axis_retries()
                    self._auto_leg = "wait_layer"
                    # 新层抢占已离开UV保持段，即使暂停阻止定位也要先关灯。
                    self._auto_uv_update()
                    self.event_queue = deque(
                        (ts, ev) for ts, ev in self.event_queue
                        if not PASS_READY_PATTERN.fullmatch(ev)
                    )
                    self.event_list.delete(0, "end")
                    for ts, ev in self.event_queue:
                        self.event_list.insert("end", f"[{ts}] {ev}")
                    self.event_count_var.set(f"{len(self.event_queue)} 条")
                    if 1 <= layer <= self._job_total_layers:
                        self._job_current_layer = layer
                        self._update_job_progress()
                        if layer == self._job_total_layers:
                            self._layer_listening = False
                            self._append_log(
                                f"[图层] 已监听到最后一层 {layer}/"
                                f"{self._job_total_layers}\n")
                    else:
                        self._append_log(
                            f"[图层] LAYER={layer} 超出任务总层数 "
                            f"{self._job_total_layers}，忽略进度更新\n")
                # 立即消费当前层并执行 Z/Y 定位，不受上一层状态影响
                self._try_start_layer(layer)
                return
            m = PASS_READY_PATTERN.match(line.strip())
            if m:
                cur, total = (int(value) for value in m.groups()[:2])
                step = float(m.group(3))
                empty = int(m.group(4))
                self._append_log(
                    f"[PASS] 就绪 CURRENT={cur} TOTAL={total} STEP={step} EMPTY={empty}\n")
                self._try_start_pass(line.strip(), cur, total, step, empty)
                return
            if "PRESS_INK" in line:
                if re.fullmatch(r"OK PRESS_INK SECONDS=\d+(?:\.\d+)? "
                                r"RESULT=\w+ STATE=OFF", line.strip()):
                    self._maintenance_pending.discard("PRESS_INK")
                # 接受回复不能当成完成；仅确认最终 OFF 后解除维护门禁。
                self._append_log(f"[压墨] {line}\n")
                return
            if line.startswith("ERR FLASH "):
                self._maintenance_pending.discard("FLASH")
                if self._timed_flash_channel is not None and channel is self._timed_flash_channel:
                    self._finish_timed_flash(False, "MFC 拒绝闪喷命令，请检查 MFC 状态")
                return
            m = FLASH_RESPONSE_PATTERN.fullmatch(line.strip())
            if m:
                self._maintenance_pending.discard("FLASH")
                before, after = m.group(1), m.group(2)
                self.flash_on = after == "ON"
                self.flash_btn.config(text=f"持续闪喷: {'开' if self.flash_on else '关'}")
                self._append_log(f"[闪喷] 状态: {before} -> {after}\n")
                if self._timed_flash_channel is not None and channel is self._timed_flash_channel:
                    if self._timed_flash_stopping and after == "OFF":
                        self._finish_timed_flash(True)
                    elif (not self._timed_flash_stopping and before == "OFF"
                          and after == "ON" and self._timed_flash_after is None):
                        self._clear_timed_flash_timer("_timed_flash_reply_after")
                        self._timed_flash_after = self.after(TIMED_FLASH_MS, self._stop_timed_flash)
                    elif after == "OFF":
                        self._finish_timed_flash(False, "MFC 未确认开启定时闪喷")
            elif FLASH_ACCEPTED in line:
                self._append_log(f"[闪喷] 已接受: {FLASH_ACCEPTED}\n")
            elif line.startswith("未知命令"):
                self._append_log(f"[闪喷] 未知命令回复: {line}\n")
        self._post_ui(update)

    # ---------- 编码器维护（独立于打印/暂停状态机） ----------

    def _encoder_active(self):
        return self._reset_workflow is not None and self._reset_workflow.active

    def _reset_ready(self):
        return (self.sender.connected and self.sender.sock is self._reset_plc_socket
                and self.scan.connected and self.scan.ready
                and self.scan.sock is self._reset_scan_socket)

    def _set_reset_lock(self, locked):
        if not locked:
            for widget, state in self._reset_widget_states:
                widget.configure(state=state)
            self._reset_widget_states.clear()
            return

        def visit(widget):
            if widget is self.estop_btn:
                return
            if "state" in widget.keys():
                self._reset_widget_states.append((widget, widget.cget("state")))
                widget.configure(state="disabled")
            for child in widget.winfo_children():
                visit(child)

        for root in (self._axis_frame, self._device_frame):
            visit(root)
        self._reset_widget_states.append((self.pause_btn, self.pause_btn.cget("state")))
        self.pause_btn.configure(state="disabled")

    def _invalidate_reset_channel(self, channel):
        """接收/断线线程调用；ScanClient 持锁，只同步撤销对应 guard。"""
        binding = self._reset_channel_guard
        if binding is not None and binding[0] is channel:
            self.sender.revoke_guard(binding[1])

    def _next_encoder_token(self):
        self._encoder_token += 1
        return self._encoder_token

    def _start_encoder_reset(self):
        if (self._encoder_active() or self._auto_active or self._pending
                or self._maintenance_pending or self.flash_on
                or self._press_ink_repeat_enabled or self._press_ink_repeat_after is not None
                or self._flash_pausing or self._timed_flash_channel is not None
                or self._server_stop_after is not None or not self.sender.idle):
            self._append_log("[重置编码] 拒绝：打印/运动/维护任务正忙\n")
            return
        if (not self.sender.connected or self.sender.sock is None
                or self._plc_status_socket is not self.sender.sock
                or not self.scan.connected or not self.scan.ready or self.scan.sock is None):
            self._append_log("[重置编码] 拒绝：PLC 尚无当前连接 POS 或 MFC 未就绪\n")
            return
        lo, hi = AXIS_LIMITS["X"]
        if not (lo <= X_HOME <= hi and lo <= X_ZERO <= hi):
            self._append_log(
                f"[重置编码] 拒绝：X 行程必须包含配置的零点位置 {fmt_pos(X_ZERO)} "
                f"和起始位置 {fmt_pos(X_HOME)}\n")
            return
        # 与 MFC 失效 hook 同步发布 guard，避免“EOF 已撤销完才发布新 guard”的空窗。
        with self.scan._lock:
            channel_ready = self.scan.connected and self.scan.ready and self.scan.sock is not None
            if channel_ready:
                self._reset_plc_socket = self.sender.sock
                self._reset_scan_socket = self.scan.sock
                self._reset_safety = threading.Event()
                self._reset_motion_sent = threading.Event()
                self._reset_safety.set()
                self._reset_channel_guard = (self._reset_scan_socket, self._reset_safety)
                self._reset_gate.set()
        if not channel_ready:
            self._append_log("[重置编码] 拒绝：MFC 在启动前失效\n")
            return
        self._reset_workflow = EncoderResetWorkflow(
            send=lambda data: self.scan._send_on_socket(self._reset_scan_socket, data),
            move=self._reset_move, stop=self._reset_stop_motion,
            ready=self._reset_ready, schedule=self.after, unschedule=self.after_cancel,
            finished=self._reset_finished, tolerance=POS_TOLERANCE,
            token_factory=self._next_encoder_token,
            zero_position=X_ZERO, home_position=X_HOME,
            progress=self._reset_progress)
        self._set_reset_lock(True)
        self.status_var.set("重置编码维护中：三轴已锁定，等待预约/零点停稳/复位后2秒")
        self._append_log(
            f"[重置编码] 开始预约；零点 X={fmt_pos(X_ZERO)} 并确认停稳 "
            f"→ MFC复位指令 → 等待2秒 → 起始位置 X={fmt_pos(X_HOME)}\n")
        if not self._reset_workflow.start():
            self._reset_finished(False, "连接在启动前失效")

    def _reset_progress(self, message):
        self.status_var.set(message)
        self._append_log(f"[重置编码] {message}\n")

    def _reset_move(self, target, token, phase):
        if not self._reset_ready() or not self._encoder_active():
            return False
        workflow = self._reset_workflow
        return self.sender.send_command(
            f"x={fmt_pos(target)}", safety=self._reset_safety,
            on_sent=lambda sent_at: self._post_ui(
                workflow.motion_sent, token, phase, sent_at),
            sent_event=self._reset_motion_sent)

    def _reset_stop_motion(self):
        if self._reset_safety is not None:
            self.sender.cancel_guarded_motion(
                self._reset_safety, self._reset_motion_sent, self._reset_plc_socket)

    def _reset_finished(self, success, reason):
        if self._reset_safety is not None:
            self._reset_safety.clear()
        self._reset_safety = None
        self._reset_channel_guard = None
        self._reset_motion_sent = None
        self._reset_gate.clear()
        self._set_reset_lock(False)
        self.status_var.set(reason)
        self._append_log(f"[重置编码] {'完成' if success else '安全中止'}：{reason}\n")

    def _abort_encoder_reset(self, reason):
        if self._encoder_active():
            self._reset_workflow.abort(reason)

    # ---------- 轴控制 ----------

    def _check_range(self, axis: str, target: float) -> bool:
        lo, hi = AXIS_LIMITS[axis]
        if not (lo <= target <= hi):
            messagebox.showwarning(
                "超出行程",
                f"{axis} 轴目标位置 {fmt_pos(target)} 超出行程范围 [{fmt_pos(lo)}, {fmt_pos(hi)}]")
            return False
        return True

    def _move_absolute(self, axis: str):
        if self._encoder_active():
            return
        try:
            target = float(self.target_vars[axis].get().strip())
        except ValueError:
            messagebox.showerror("错误", f"{axis} 轴目标位置必须是数字")
            return
        if not self._check_range(axis, target):
            return
        self.sender.send_command(f"{axis.lower()}={fmt_pos(target)}")
        self._wait_target(axis, target)

    def _move_to(self, axis: str, target: float):
        """移动到指定绝对位置（快捷按钮用）"""
        if self._encoder_active():
            return
        if not self._check_range(axis, target):
            return
        self.sender.send_command(f"{axis.lower()}={fmt_pos(target)}")
        self._wait_target(axis, target)

    def _jog(self, axis: str, direction: int):
        if self._encoder_active():
            return
        try:
            step = abs(float(self.step_var.get().strip()))
        except ValueError:
            messagebox.showerror("错误", "点动步长无效")
            return
        delta = step * direction
        target = self.positions[axis] + delta
        if not self._check_range(axis, target):
            return
        self.sender.send_command(f"{axis.lower()}{'+' if delta >= 0 else '-'}{fmt_pos(abs(delta))}")
        self._wait_target(axis, target)

    # ---------- 运动锁定（按轴独立） ----------

    def _wait_target(self, axis: str, target: float, retry_timeout_ms: int = None):
        """登记运动目标并锁定该轴的控件，直到设备上报到达。

        retry_timeout_ms: 自动流程中发送指令后超时未到位时，自动按目标
        绝对位置重新发送指令（None/0 表示关闭重发，无限等待）。
        """
        if self._encoder_active():
            return
        # If the axis is already at the requested target, some devices do not
        # emit a subsequent status frame.  Advance immediately so the
        # automatic workflow cannot remain stuck waiting for arrival.
        if self._auto_active and abs(self.positions.get(axis, target) - target) <= POS_TOLERANCE:
            self._pending.pop(axis, None)
            self._cancel_axis_retry(axis)
            self._auto_advance()
            self._auto_uv_update()
            return
        self._pending[axis] = target
        self._set_axis_enabled(axis, False)
        if not self._auto_active:
            self.status_var.set(f"{axis} 轴运动中... 到达目标位置后才能再次操作该轴")
        if retry_timeout_ms:
            self._schedule_axis_retry(axis, target, retry_timeout_ms)

    def _cancel_axis_retry(self, axis: str):
        """取消某轴的到位超时重发定时器。"""
        after_id = self._retry_timers.pop(axis, None)
        if after_id is not None:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass

    def _cancel_all_axis_retries(self):
        """取消所有轴的到位超时重发定时器。"""
        for axis in list(self._retry_timers):
            self._cancel_axis_retry(axis)

    def _schedule_axis_retry(self, axis: str, target: float, timeout_ms: int):
        """超时仍未到位时重新发送一次目标绝对位置指令，而不是无限等待。

        重发使用绝对位置指令：若设备已部分执行了上一次相对移动，
        重发相对指令会导致越位累积，绝对指令则天然幂等。
        """
        self._cancel_axis_retry(axis)

        def _on_timeout():
            self._retry_timers.pop(axis, None)
            if not self._auto_active or self._pending.get(axis) != target:
                return  # 已到位、目标已变更或循环已结束
            # 设备只接受两位小数的坐标，浮点目标值必须格式化后再发送
            cmd = f"{axis.lower()}={target:.2f}"
            self._append_log(
                f"[自动] {axis} 轴 {timeout_ms} ms 内未到位，"
                f"重新发送指令 {cmd}\n")
            if axis == "Y" and self._preview_y_guard is not None:
                if not self.sender.send_command(cmd, safety=self._preview_y_guard):
                    self._abort_pass_preview("预移 Y 重发失败，PLC 连接已失效")
                    return
            else:
                self.sender.send_command(cmd)
            self._schedule_axis_retry(axis, target, timeout_ms)

        self._retry_timers[axis] = self.after(timeout_ms, _on_timeout)

    def _set_axis_enabled(self, axis: str, enabled: bool):
        state = "normal" if enabled else "disabled"
        for w in self.axis_widgets[axis]:
            w.config(state=state)

    def _set_auto_widgets(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for w in self.auto_widgets:
            w.config(state=state)

    def _lock_auto_group(self):
        """自动循环期间锁定 X、Y、Z 三轴及循环参数控件（UV / 滚子不受影响）"""
        for axis in AXIS_LIMITS:
            self._set_axis_enabled(axis, False)
        self._set_auto_widgets(False)
        self.status_var.set("自动循环运行中... X/Y/Z 轴已锁定")

    def _unlock_auto_group(self):
        for axis in AXIS_LIMITS:
            self._set_axis_enabled(axis, True)
        self._set_auto_widgets(True)

    def _unlock_all(self):
        for axis in self.axis_widgets:
            self._set_axis_enabled(axis, True)
        self._set_auto_widgets(True)

    def _check_arrival(self):
        """每次收到状态帧后调用：到达的轴解锁；自动循环时推进下一段"""
        if self._encoder_active():
            return  # 编码器维护仅由带接收时间的新 POS 推进，绝不使用 positions 缓存。
        arrived = [a for a, t in self._pending.items()
                   if abs(self.positions[a] - t) <= POS_TOLERANCE]
        for a in arrived:
            del self._pending[a]
            self._cancel_axis_retry(a)
        if not arrived:
            return
        if self._auto_active:
            # 自动循环期间 X/Y/Z 三轴全部锁定，到达后不单独解锁
            if not self._pending:
                if arrived:
                    self._append_log(
                        f"[自动] {','.join(arrived)} 已到位，继续执行下一流程\n")
                self._auto_advance()
                self._auto_uv_update()
                if not self._auto_active:
                    # 循环刚结束/中止
                    self._unlock_auto_group()
                    self.status_var.set(
                        f"已连接 {DEVICE_HOST}:{DEVICE_PORT}（自动循环结束）")
            return  # 自动循环期间三轴保持锁定
        for a in arrived:
            self._set_axis_enabled(a, True)
        if not self._pending:
            self.status_var.set(f"已连接 {DEVICE_HOST}:{DEVICE_PORT}（已到达目标位置）")

    # ---------- X 轴自动循环 ----------

    def _update_cycle_info(self):
        self.cycle_info_var.set(
            f"大循环剩余: {self._outer_remaining}，内循环剩余: {self._auto_remaining}")

    def _update_auto_counts(self):
        """刷新闪喷计数显示。"""
        self.auto_count_var.set(f"闪喷计数: {self._flash_count}")

    def _update_job_progress(self):
        """刷新服务器打印任务的当前层/总层数显示。"""
        self.job_progress_var.set(
            f"打印进度: {self._job_current_layer}/{self._job_total_layers}")

    def _update_pass_progress(self):
        """刷新服务器打印任务的当前 PASS/总 PASS 数显示。"""
        self.pass_progress_var.set(
            f"PASS进度: {self._pass_current}/{self._pass_total}")

    def _defer_next_action(self) -> bool:
        """暂停时保留当前流程段，等用户恢复后再推进下一动作。"""
        if not self._workflow_paused:
            return False
        self.status_var.set("已暂停：下一动作等待恢复")
        return True

    def _reset_workflow_pause(self):
        """停止、完成或断开时清除暂停状态。"""
        self._workflow_paused = False
        self.sender.cancel_motion()
        self._clear_pass_preview()
        self.pause_btn.config(text="暂停")

    def _toggle_workflow_pause(self):
        if self._encoder_active():
            return
        if not self._workflow_paused:
            self._workflow_paused = True
            self.pause_btn.config(text="恢复")
            self.status_var.set("已请求暂停：当前动作继续，下一动作等待恢复")
            self._append_log("[暂停] 当前动作继续执行，下一动作将等待恢复\n")
            return
        self._workflow_paused = False
        self.pause_btn.config(text="暂停")
        self.status_var.set("已恢复，继续执行后续动作")
        self._append_log("[暂停] 已恢复，继续执行后续动作\n")
        self._resume_workflow()

    def _resume_workflow(self):
        """按保留的流程段恢复；尚未完成的当前动作不作重复推进。"""
        if not self._auto_active or self._workflow_paused:
            return
        self._apply_pass_preview()
        if (self._pending or self._timed_flash_done is not None
                or self._server_stop_after is not None):
            return
        leg = self._auto_leg
        if leg == "prehome":
            if self._prehome_pending_start:
                self._start_prehome()
            else:
                self._auto_advance()
        elif leg == "wait_layer":
            self._try_start_layer()
        elif leg == "wait_pass_ready":
            self._try_start_pass()
        elif leg == "wait_after_pass_stop":
            self._resume_after_pass_stop()
        elif self._flash_pausing or leg == "server_flash_pause":
            self._proceed_after_flash()
        else:
            self._auto_advance()

    def _start_prehome(self):
        """开始任务的 X 回起始位置动作；恢复暂停时也从这里继续。"""
        if (not self._auto_active or self._auto_leg != "prehome"
                or self._pending or self._defer_next_action()):
            return
        self._prehome_pending_start = False
        self._append_log(f"[自动] 移动 X 到起始位置 {fmt_pos(X_HOME)}\n")
        self.sender.send_command(f"x={fmt_pos(X_HOME)}")
        self._wait_target("X", X_HOME)
        self._auto_uv_update()

    def _start_job(self, total_layers: int):
        """服务器 START_JOB 事件：新的任务逻辑，不复用 _start_auto。

        由服务器广播事件（START_JOB / LAYER_START / PASS_READY）驱动。
        当前仅锁定 X/Y/Z 三轴（循环参数不参与锁定，下方流程不会用到）。
        """
        if self._encoder_active():
            before_reservation = self._reset_workflow.phase == "begin"
            self._abort_encoder_reset("START_JOB 与维护冲突")
            if not before_reservation:
                return
        # 每次 START_JOB 都视为新任务，清空上一任务的队列、目标和定时器。
        if self._pass_preview_applied is not None:
            self._abort_pass_preview("新任务到达时，上一任务已预移的 Y 尚未确认")
            return
        self.sender.cancel_motion()
        self._pass_preview = None
        self._pending.clear()
        self._cancel_all_axis_retries()
        self._cancel_flash_pause()
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._flash_count = 0
        self._update_auto_counts()
        self._auto_active = True
        self._auto_mode = "server"
        # Y 起始位置统一使用配置项，不再记录任务开始时的当前位置。
        self._y_start = Y_HOME
        self._job_current_layer = 0
        self._job_total_layers = total_layers
        self._active_layer = 0
        self._layer_listening = total_layers > 0
        self._pass_current = 0
        self._pass_total = 0
        self._update_job_progress()
        self._update_pass_progress()
        self.eta_var.set("")
        self.cycle_info_var.set("")
        self._append_log("[自动] 服务器开始任务，进入自动循环\n")
        # 仅锁定 X/Y/Z 三轴
        for axis in AXIS_LIMITS:
            self._set_axis_enabled(axis, False)
        self._append_log(
            f"[自动] 使用配置的 Y 起始位置 {fmt_pos(self._y_start)}\n")
        self._auto_leg = "prehome"
        self._prehome_pending_start = True
        self._start_prehome()

    def _complete_server_job(self):
        """收到服务端 PRINT_JOB_COMPLETED 后清理任务，并清空 Y 初始位置。"""
        self._auto_active = False
        self._auto_mode = None
        self._auto_leg = "complete"
        self._auto_leg = "complete"
        self._layer_listening = False
        self._active_layer = 0
        self._job_current_layer = 0
        self._job_total_layers = 0
        self._pass_current = 0
        self._pass_total = 0
        self._outer_remaining = 0
        self._pending.clear()
        self._cancel_all_axis_retries()
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._cancel_flash_pause()
        self._reset_workflow_pause()
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._unlock_auto_group()
        self.cycle_info_var.set("")
        self.eta_var.set("")
        self._update_job_progress()
        self._update_pass_progress()
        if self._auto_uv_enabled():
            self._set_uv(False)
        self._y_start = 0.0
        self._auto_ystep = 10.0
        self._inner_total = 0
        self._auto_remaining = 0
        self._flash_count = 0
        self._update_auto_counts()
        self._auto_eta = 0.0
        self._play_finish_sound()
        self.status_var.set("打印完成，全部流程已结束")
        self._append_log(
            "[自动] 打印完成，已结束全部流程并清空 Y 初始位置\n")

    def _start_manual_auto(self):
        try:
            count = int(self.cycle_var.get().strip())
            if count < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("错误", "循环次数必须是正整数")
            return
        try:
            outer = int(self.outer_var.get().strip())
            if outer < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("错误", "大循环次数必须是正整数")
            return
        try:
            ystep = abs(float(self.ystep_var.get().strip()))
            if round(ystep, 2) != ystep:
                raise ValueError
        except ValueError:
            messagebox.showerror("错误", "Y 步进必须是非负数字，最多两位小数")
            return
        if "X" in self._pending or "Y" in self._pending:
            messagebox.showwarning("提示", "X 或 Y 轴正在运动中，请等待到达后再开始自动循环")
            return
        try:
            uv_dist = float(self.uv_dist_var.get().strip())
            if not (0 <= uv_dist <= X_END):
                raise ValueError
        except ValueError:
            if self._auto_uv_enabled():
                messagebox.showerror("错误", f"UV灯水平偏移必须是 0 ~ {fmt_pos(X_END)} 之间的数字")
                return
            uv_dist = X_END  # 未启用自动UV灯时该值无意义
        self._uv_dist = uv_dist
        # 闪喷间隔只由 config.toml 的 [flash].interval 配置，不在 UI 修改。
        self._flash_interval = FLASH_INTERVAL_DEFAULT
        self._flash_count = 0
        self._update_auto_counts()
        self._cancel_flash_pause()
        self._auto_ystep = ystep
        self._inner_total = count
        self._auto_remaining = count
        self._outer_remaining = outer
        self._y_start = Y_HOME
        self._auto_active = True
        self._auto_mode = "manual"
        self._auto_eta = self._estimate_auto_time(count, outer, ystep)
        self.eta_var.set(f"预计完成时间: {fmt_duration(self._auto_eta)}")
        self._update_cycle_info()
        self._append_log(
            f"[自动] 开始: 大循环 {outer} 组 x 内循环 {count} 次"
            f"（X: {fmt_pos(X_HOME)} <-> {fmt_pos(X_END)}，循环间 Y "
            f"{'-' if Y_STEP_DIR < 0 else '+'}{fmt_pos(ystep)}，"
            f"Y 起始位置 {fmt_pos(self._y_start)}）\n")
        self._append_log(f"[自动] 预计完成时间: {fmt_duration(self._auto_eta)}\n")
        self._lock_auto_group()
        # 先回起始位置，避免当前 X 位置不确定
        self._auto_leg = "prehome"
        self._prehome_pending_start = True
        self._start_prehome()

    def _stop_manual_auto(self):
        if not self._auto_active:
            return
        self._auto_active = False
        self._auto_mode = None
        self._auto_leg = "stopped"
        self._outer_remaining = 0
        self._pending.clear()
        self._cancel_all_axis_retries()
        self._cancel_flash_pause()
        self._reset_workflow_pause()
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._unlock_auto_group()
        self.cycle_info_var.set("")
        self.eta_var.set("")
        self._pass_current = self._pass_total = 0
        self._update_pass_progress()
        self._set_uv(False)
        self._set_uv(False)
        self._append_log("[自动] 已停止（当前这段运动会继续走完）\n")

    def _auto_abort(self, reason: str):
        """异常终止自动循环（如 Y 步进超出行程）"""
        self._auto_active = False
        self._auto_mode = None
        self._auto_leg = "aborted"
        self._outer_remaining = 0
        self._pending.clear()
        self._cancel_all_axis_retries()
        self._cancel_flash_pause()
        self._reset_workflow_pause()
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._unlock_auto_group()
        self.cycle_info_var.set("")
        self.eta_var.set("")
        self._pass_current = self._pass_total = 0
        self._update_pass_progress()
        self._set_uv(False)
        self._append_log(f"[自动] 已中止: {reason}\n")
        messagebox.showwarning("自动循环中止", reason)

    def _flash_pause(self):
        """达到闪喷间隔时，先 X 正向偏移再执行维护闪喷。"""
        self._flash_pausing = True
        self._append_log(
            f"[自动] X 到达终点，维护闪喷（间隔 {self._flash_interval}），暂停\n")
        if (self._auto_mode == "server" and FLASH_X_OFFSET > 0):
            target = self.positions["X"] + FLASH_X_OFFSET
            if not (AXIS_LIMITS["X"][0] <= target <= AXIS_LIMITS["X"][1]):
                self._auto_abort(
                    f"维护闪喷前 X 正向偏移目标 {fmt_pos(target)} 超出行程 "
                    f"[{fmt_pos(AXIS_LIMITS['X'][0])}, {fmt_pos(AXIS_LIMITS['X'][1])}]")
                return
            self._auto_leg = "server_flash_offset"
            self._append_log(
                f"[自动] 维护闪喷前 X 正向偏移 {fmt_pos(FLASH_X_OFFSET)} "
                f"-> {fmt_pos(target)}，等待到位后开启闪喷\n")
            self.sender.send_command(f"x+{fmt_pos(FLASH_X_OFFSET)}")
            self._wait_target("X", target)
            self._auto_uv_update()
            return
        self._do_flash_pause()

    def _do_flash_pause(self):
        """维护闪喷与界面的「闪喷 2 秒」使用同一流程。"""
        if not self._start_timed_flash(on_done=self._on_maintenance_flash_done):
            self._on_maintenance_flash_done(False, "无法启动维护闪喷，请检查 MFC 连接和闪喷状态")
            return
        self.status_var.set("维护闪喷：确认开启后闪喷 2 秒")

    def _on_maintenance_flash_done(self, success, reason):
        if not self._auto_active:
            return
        if success:
            self._proceed_after_flash()
        else:
            self._auto_abort(reason)

    def _proceed_after_flash(self):
        """结束闪喷确认后，按手动/服务端任务类型继续对应流程。"""
        if not self._auto_active or self._defer_next_action():
            return
        self._flash_pausing = False
        if (self._auto_mode == "server"
                and self._auto_leg == "server_flash_pause"):
            self._append_log(
                "[自动] 维护闪喷完成，开始终点后的配置等待\n")
            self._start_server_stop_wait()
            return
        self._auto_leg = "home"
        self.sender.send_command(f"x={fmt_pos(X_HOME)}")
        self._wait_target("X", X_HOME)
        self._auto_uv_update()

    def _cancel_flash_pause(self):
        """不再继续打印，但保留已经发出的闪喷的自动关闭。"""
        self._clear_timed_flash_timer("_server_stop_after")
        self._timed_flash_done = None
        self._flash_pausing = False

    def _z_step_down(self):
        """X 循环累计计数达阈值时，按配置下降 Z（不阻塞手动循环）。"""
        target = self.positions["Z"] - X_CYCLE_Z_STEP
        if not (AXIS_LIMITS["Z"][0] <= target <= AXIS_LIMITS["Z"][1]):
            self._append_log(
                f"[自动] Z 轴下降超出行程，跳过: 目标 {fmt_pos(target)}\n")
            return
        self.sender.send_command(f"z-{fmt_pos(X_CYCLE_Z_STEP)}")
        self._append_log(
            f"[自动] X 循环计数达 {X_CYCLE_COUNT_LIMIT}，"
            f"Z 轴下降 {fmt_pos(X_CYCLE_Z_STEP)} -> {fmt_pos(target)}\n")

    def _start_server_layer_positioning(self):
        """服务端新层开始时先按 X 循环计数下降 Z，再让 Y 回初始位置。"""
        if not (self._auto_active and self._auto_mode == "server"):
            return
        layer = self._active_layer
        if layer > 0 and layer % X_CYCLE_COUNT_LIMIT == 0:
            target = self.positions["Z"] - X_CYCLE_Z_STEP
            if not (AXIS_LIMITS["Z"][0] <= target <= AXIS_LIMITS["Z"][1]):
                self._auto_abort(
                    f"打印层数 {layer} 达到 {X_CYCLE_COUNT_LIMIT} 的倍数，但 Z 下降目标 "
                    f"{fmt_pos(target)} 超出行程 "
                    f"[{fmt_pos(AXIS_LIMITS['Z'][0])}, {fmt_pos(AXIS_LIMITS['Z'][1])}]")
                return
            self._auto_leg = "layer_zstep"
            self.sender.send_command(f"z-{fmt_pos(X_CYCLE_Z_STEP)}")
            self._wait_target("Z", target)
            self._append_log(
                f"[自动] 打印到第 {layer} 层（达到 {X_CYCLE_COUNT_LIMIT} 的倍数），"
                f"Z 下降 {fmt_pos(X_CYCLE_Z_STEP)} -> {fmt_pos(target)}\n")
            self._auto_uv_update()
            return
        self._start_server_layer_yhome()

    def _start_server_layer_yhome(self):
        """服务端新层开始时让 Y 回到任务初始位置并等待到位。"""
        if not (AXIS_LIMITS["Y"][0] <= self._y_start <= AXIS_LIMITS["Y"][1]):
            self._auto_abort(
                f"Y 初始位置 {fmt_pos(self._y_start)} 超出行程")
            return
        self._auto_leg = "layer_yhome"
        # prehome 已经回过 Y；当前连接确实上报了相同位置时，不再排第二条 y=50。
        if (self.sender.connected and self._plc_status_socket is self.sender.sock
                and self.positions["Y"] == self._y_start):
            self._auto_advance()
            return
        self._append_log(
            f"[自动] 新层开始，Y 移动到初始位置 {fmt_pos(self._y_start)}\n")
        self.sender.send_command(f"y={fmt_pos(self._y_start)}")
        self._wait_target("Y", self._y_start, retry_timeout_ms=Y_TIMEOUT_MS)
        self._auto_uv_update()

    def _begin_layer_motion(self):
        """手动流程收到 LAYER_START 后，从起始位置开始向终点运动。"""
        if not self._auto_active or self._auto_leg != "wait_layer":
            return
        self._begin_x_end_motion()

    def _set_x_speed(self, speed: int):
        """Set PLC X-axis speed before a PASS movement.

        只保证下限 1，上限交由设备约束，代码不做限制。
        """
        speed = max(1, int(speed))
        self.sender.send_command(f"V={speed}")
        self._append_log(f"[自动] 设置 X 轴速度 V={speed}\n")

    def _begin_x_end_motion(self):
        """去程始终使用 x_end；自动 UV 只控制灯。"""
        self._auto_leg = "end"
        if self._auto_mode == "server":
            self.status_var.set(f"PASS {self._pass_current}/{self._pass_total}，等待 X 到达 {fmt_pos(X_END)} mm")
        self._set_x_speed(X_SPEED_OUTBOUND)
        self._append_log(
            f"[自动] 使用配置文件的 X 终点位置 {fmt_pos(X_END)}\n")
        self.sender.send_command(f"x={fmt_pos(X_END)}")
        self._wait_target("X", X_END)

    def _receive_pass_preview(self, channel, layer, previous, upcoming, total, step):
        if not (channel is not None and channel is self.scan.sock
                and self._auto_active and self._auto_mode == "server"
                and self._active_layer == layer and self._pass_current == previous
                and self._pass_total == total and 1 <= previous < upcoming <= total
                and -(2**31) <= step < 2**31
                and self._auto_leg in ("end", "server_flash_offset", "server_flash_pause",
                                      "wait_after_pass_stop", "pass_return_home")
                and self._pass_preview_applied is None):
            return
        preview = (channel, layer, previous, upcoming, total, step)
        if self._pass_preview is not None and self._pass_preview != preview:
            self._pass_preview = None  # 两条不一致的预告不驱动运动。
            return
        self._pass_preview = preview
        self._apply_pass_preview()

    def _apply_pass_preview(self):
        preview = self._pass_preview
        if (preview is None or self._auto_leg != "pass_return_home"
                or "X" not in self._pending or "Y" in self._pending
                or self._workflow_paused):
            return
        channel, layer, previous, upcoming, total, step = preview
        self._pass_preview = None
        if (channel is not self.scan.sock or (layer, previous, total) !=
                (self._active_layer, self._pass_current, self._pass_total)):
            return
        delta = self._pass_step_mm(step)
        target = float(f"{self.positions['Y'] + delta:.2f}")
        # 小步进不能用现有到位容差可靠追踪，沿用串行流程。
        if (abs(delta) <= POS_TOLERANCE or abs(self.positions['Y'] - target) <= POS_TOLERANCE
                or not AXIS_LIMITS["Y"][0] <= target <= AXIS_LIMITS["Y"][1]):
            return
        guard = threading.Event()
        guard.set()
        if not self.sender.send_command(f"y={target:.2f}", safety=guard):
            self._abort_pass_preview("无法发送预移 Y 命令，检查 PLC 连接")
            return
        self._preview_y_guard = guard
        self._pass_preview_applied = preview
        self._append_log(f"[自动] X 回程，同时预移 PASS {upcoming}/{total} 的 Y 至 {target:.2f} mm\n")
        self._wait_target("Y", target, retry_timeout_ms=Y_TIMEOUT_MS)

    def _clear_pass_preview(self):
        if self._preview_y_guard is not None:
            self.sender.revoke_guard(self._preview_y_guard)
            self._preview_y_guard = None
        self._pass_preview = self._pass_preview_applied = None

    def _abort_pass_preview(self, reason):
        self._clear_pass_preview()
        if self._pending:
            self.sender.send_urgent(CMD_ESTOP)
        self._auto_abort(reason)

    @staticmethod
    def _pass_step_mm(step):
        # STEP 是 μm，按 0.01 mm 四舍五入（远离 0）。
        magnitude = ((abs(step) + 5) // 10) / 100.0
        return -magnitude if step < 0 else magnitude

    def _try_start_pass(self, received_event=None, current=None, total=None,
                        step=None, empty=None):
        """wait_pass_ready 时消费一条合法 PASS_READY，并执行当前 PASS 的 X 运动。"""
        if not (self._auto_active and self._auto_mode == "server"
                and self._auto_leg == "wait_pass_ready"):
            return
        if self._defer_next_action():
            return
        event = received_event
        if event is None:
            # 等待期间服务端可能已连续跳过多个空 PASS，优先使用最新事件。
            for _, queued_event in reversed(self.event_queue):
                match = PASS_READY_PATTERN.fullmatch(queued_event)
                if match:
                    current, total = (int(value) for value in match.groups()[:2])
                    step = float(match.group(3))
                    empty = int(match.group(4))
                    event = queued_event
                    break
        if (event is None or current is None or total is None
                or total < 1 or not 1 <= current <= total):
            return
        preview_applied = self._pass_preview_applied
        if preview_applied is not None:
            channel, layer, previous, upcoming, expected_total, expected_step = preview_applied
            same_context = (channel is self.scan.sock and layer == self._active_layer
                            and total == expected_total)
            if same_context and empty == 1 and previous < current < upcoming:
                self._remove_event(event)
                return  # 空 PASS 不移动；保留预移结果给后续非空 PASS。
            if not (same_context and current == upcoming and empty == 0 and step == expected_step):
                self._abort_pass_preview("PASS_READY 与已执行的 Y 预移不一致")
                return
        self._clear_pass_preview()
        queued_pass_events = [
            queued_event for _, queued_event in self.event_queue
            if PASS_READY_PATTERN.fullmatch(queued_event)
        ]
        stale_count = max(0, len(queued_pass_events) - 1)
        # 当前选中的是最新 PASS_READY；同一等待窗口内更早的 PASS_READY 已过期，
        # 一并移除，不能在后续 X 回起点后再次执行。
        for queued_event in dict.fromkeys(queued_pass_events):
            self._remove_event(queued_event)
        if stale_count:
            self._append_log(
                f"[自动] 已跳过 {stale_count} 条过期 PASS_READY，"
                f"与服务端最新 PASS {current}/{total} 对齐\n")
        self._pass_current = current
        self._pass_total = total
        self._update_pass_progress()
        self._append_log(
            f"[自动] 开始 PASS {current}/{total}（STEP={step}, EMPTY={empty}）\n")
        if empty == 1:
            self._append_log(
                f"[自动] PASS {current}/{total} EMPTY=1，跳过 Y/X 运动\n")
            self._finish_server_pass()
            return
        if preview_applied is not None:
            self._append_log("[自动] 已确认预移 PASS，X/Y 均到位，开始 X 去程\n")
            self._begin_x_end_motion()
            return
        step_mm = self._pass_step_mm(step)
        if step_mm == 0:
            self._append_log(
                f"[自动] PASS STEP={step} μm，四舍五入为 0.00 mm，跳过 Y 移动\n")
            self._begin_x_end_motion()
            return
        # 只计算一次绝对目标。ACK 丢失时重发同一坐标，不会再走一遍 STEP。
        y_target = round(self.positions["Y"] + step_mm, 2)
        if not (AXIS_LIMITS["Y"][0] <= y_target <= AXIS_LIMITS["Y"][1]):
            self._auto_abort(
                f"PASS STEP 后 Y 目标 {fmt_pos(y_target)} 超出行程 "
                f"[{fmt_pos(AXIS_LIMITS['Y'][0])}, {fmt_pos(AXIS_LIMITS['Y'][1])}]")
            return
        self._auto_leg = "pass_ystep"
        self.status_var.set(f"PASS {current}/{total}，等待 Y 到达 {y_target:.2f} mm")
        self._append_log(
            f"[自动] PASS STEP={step} μm，Y 步进 {step_mm:+.2f} mm，绝对目标 {y_target:.2f}\n")
        if not self.sender.send_command(f"y={y_target:.2f}"):
            self._auto_abort("无法发送 PASS 的 Y 目标，PLC 连接已失效")
            return
        self._wait_target("Y", y_target, retry_timeout_ms=Y_TIMEOUT_MS)
        self._auto_uv_update()

    def _finish_server_pass(self):
        """当前服务器 PASS 完成后，先让 X 回起点；到位后再判断是否还有 PASS。"""
        if not (self._auto_active and self._auto_mode == "server"):
            return
        self._auto_leg = "pass_return_home"
        self.status_var.set(
            f"PASS {self._pass_current}/{self._pass_total} 完成，X 返回起始位置")
        self._append_log(
            f"[自动] PASS {self._pass_current}/{self._pass_total} 完成，"
            f"X 返回起始位置 {fmt_pos(X_HOME)}，到位后判断 CURRENT < TOTAL\n")
        self._set_x_speed(X_SPEED_RETURN)
        self.sender.send_command(f"x={fmt_pos(X_HOME)}")
        self._wait_target("X", X_HOME)
        self._apply_pass_preview()
        self._auto_uv_update()

    def _start_server_stop_wait(self):
        """进入服务端 PASS 到位后的配置等待。"""
        if not (self._auto_active and self._auto_mode == "server"):
            return
        self._auto_leg = "wait_after_pass_stop"
        wait_text = fmt_pos(PASS_STOP_WAIT_SECONDS)
        self.status_var.set(
            f"LAYER={self._active_layer} PASS={self._pass_current} 已到达终点，"
            f"等待 {wait_text} 秒")
        self._append_log(
            f"[自动] PASS 终点后等待 {wait_text} 秒\n")
        self._server_stop_after = self.after(
            PASS_STOP_WAIT_MS, self._resume_after_pass_stop)

    def _resume_after_pass_stop(self):
        """PASS 到达 X 终点并等待配置时长后，继续当前 PASS 流程。"""
        self._server_stop_after = None
        if not (self._auto_active and self._auto_mode == "server"
                and self._auto_leg == "wait_after_pass_stop"):
            return
        if self._defer_next_action():
            return
        self._append_log(
            f"[自动] PASS 终点后等待 {fmt_pos(PASS_STOP_WAIT_SECONDS)} 秒完成，"
            "继续 PASS 流程\n")
        self._finish_server_pass()

    def _try_start_layer(self, received_layer=None):
        """wait_layer 时，消费任意合法的 LAYER_START，并开始该层流程。

        若广播早于起始位置就位则从队列查找并消费；若广播尚未到达则保持
        wait_layer，待 LAYER_START 处理器入队后传入对应层号再次触发。
        """
        if not (self._auto_active and self._auto_leg == "wait_layer"):
            return
        if self._defer_next_action():
            return
        max_layer = self._job_total_layers if self._auto_mode == "server" else 1
        layer = received_layer
        event = None
        if layer is not None:
            candidate = f"EVENT LAYER_START LAYER={layer}"
            if any(ev == candidate for _, ev in self.event_queue):
                event = candidate
        else:
            for _, queued_event in self.event_queue:
                match = LAYER_START_PATTERN.fullmatch(queued_event)
                if match:
                    candidate_layer = int(match.group(1))
                    if 1 <= candidate_layer <= max_layer:
                        layer = candidate_layer
                        event = queued_event
                        break
        if (event is None or layer is None
                or not 1 <= layer <= max_layer):
            return
        self._remove_event(event)
        if self._auto_mode == "server":
            self._active_layer = layer
            if self._job_current_layer != layer:
                self._job_current_layer = layer
                self._update_job_progress()
            if layer == self._job_total_layers:
                self._layer_listening = False
        self._append_log(
            f"[自动] 收到 LAYER_START LAYER={layer}\n")
        if self._auto_mode == "server":
            if self._auto_leg == "wait_layer":
                self._pass_current = 0
                self._pass_total = 0
                self._update_pass_progress()
                self._start_server_layer_positioning()
        else:
            self._begin_layer_motion()

    def _auto_advance(self) -> bool:
        """一段到达后推进自动循环，返回 True 表示已发出下一段"""
        if self._defer_next_action():
            return False
        if self._auto_leg == "prehome":
            # X 回到 HOME 后，再将 Y 移动到配置的 prehome 起始位置。
            if not (AXIS_LIMITS["Y"][0] <= Y_HOME <= AXIS_LIMITS["Y"][1]):
                self._auto_abort(
                    f"prehome Y 起始位置 {fmt_pos(Y_HOME)} 超出行程")
                return False
            self._auto_leg = "prehome_yhome"
            self._append_log(
                f"[自动] prehome 完成，移动 Y 到起始位置 {fmt_pos(Y_HOME)}\n")
            self.sender.send_command(f"y={fmt_pos(Y_HOME)}")
            self._wait_target("Y", Y_HOME, retry_timeout_ms=Y_TIMEOUT_MS)
            return True
        if self._auto_leg == "prehome_yhome":
            # Y 到位后才开始等待本任务的 LAYER_START。
            self._auto_leg = "wait_layer"
            # 从队列消费任意合法的 LAYER_START；存在则先让 Y 回任务初始位置。
            self._try_start_layer()
            return True
        if self._auto_leg == "wait_layer":
            # 等待 LAYER_START 事件触发层处理
            return True
        if self._auto_leg == "wait_pass_ready":
            # 等待 PASS_READY 事件触发当前 PASS 的 X 运动
            return True
        if self._auto_leg == "layer_zstep":
            # 达到配置阈值时先等待 Z 下降到位，再让 Y 回到任务初始位置。
            self._start_server_layer_yhome()
            return True
        if self._auto_leg == "server_flash_offset":
            # X 正向偏移到位后才开启维护闪喷。
            self._auto_leg = "server_flash_pause"
            self._do_flash_pause()
            return True
        if self._auto_leg == "layer_yhome":
            # 每层开始时 Y 回到任务初始位置，到位后再进入 PASS 循环。
            self._auto_leg = "wait_pass_ready"
            self.status_var.set("Y 已回到初始位置，等待 PASS_READY")
            self._append_log("[自动] Y 已回到初始位置，等待 PASS_READY\n")
            self._try_start_pass()
            return True
        if self._auto_leg == "pass_ystep":
            # 当前 PASS 的 Y 绝对目标到位后，再执行动态 X 终点流程。
            if self._pending:
                # 防御性检查：Y 未确认到位时不得发送 X。
                return True
            self._append_log("[自动] PASS Y 已到位，开始移动 X 到终点\n")
            self._begin_x_end_motion()
            return True
        if self._auto_leg == "pass_return_home":
            if self._pending:
                return True  # X 回程和预移 Y 都到位才能消费下一 PASS。
            # 每个 PASS 都先回 X_HOME；到位后才判断是否进入下一 PASS。
            if self._pass_total > 0 and self._pass_current < self._pass_total:
                self._auto_leg = "wait_pass_ready"
                self.status_var.set("X 已回到起始位置，等待下一条 PASS_READY")
                self._append_log(
                    "[自动] X 已回到起始位置，CURRENT < TOTAL，"
                    "等待下一条 PASS_READY\n")
                self._try_start_pass()
                return True
            self._pass_current = 0
            self._pass_total = 0
            self._update_pass_progress()
            self._auto_leg = "wait_layer"
            self.status_var.set("X 已回到起始位置，本层完成，等待下一层 LAYER_START")
            self._append_log(
                "[自动] X 已回到起始位置，CURRENT < TOTAL 为否，"
                "等待下一层 LAYER_START\n")
            self._try_start_layer()
            return True
        if self._auto_leg == "end":
            if self._auto_mode == "server":
                # 服务器模式以 X 到达配置终点即视为 PASS 完成，不再等待或急停。
                if not self._auto_uv_enabled():
                    self._set_uv(False)
                self._flash_count += 1
                self._update_auto_counts()
                if (self.flash_maintain_var.get()
                        and self._flash_count >= self._flash_interval):
                    self._flash_count = 0
                    self._update_auto_counts()
                    self._auto_leg = "server_flash_pause"
                    self._flash_pause()
                else:
                    self._start_server_stop_wait()
                return True
            # 到达终点 -> 计数；启用维护闪喷且达间隔时，先暂停闪喷再返回起始
            self._flash_count += 1
            # X 到达终点累计计数达阈值时，Z 轴下降（独立于闪喷计数）
            if self.flash_maintain_var.get() and self._flash_count >= self._flash_interval:
                self._flash_count = 0
                self._update_auto_counts()
                self._flash_pause()
                return True
            self._update_auto_counts()
            self._auto_leg = "home"
            self._set_x_speed(X_SPEED_RETURN)
            self.sender.send_command(f"x={fmt_pos(X_HOME)}")
            self._wait_target("X", X_HOME)
            return True
        if self._auto_leg == "ystep":
            # Y 步进完成 -> 开始下一次内循环，向终点运动
            self._auto_leg = "end"
            self.sender.send_command(f"x={fmt_pos(X_END)}")
            self._wait_target("X", X_END)
            return True
        if self._auto_leg == "yback":
            # Y 已回到起始位置 -> 开始新一组内循环
            self._auto_remaining = self._inner_total
            self._update_cycle_info()
            self._append_log(f"[自动] 开始新一组内循环（大循环剩余 {self._outer_remaining}）\n")
            self._auto_leg = "end"
            self.sender.send_command(f"x={fmt_pos(X_END)}")
            self._wait_target("X", X_END)
            return True
        # leg == "home": 回到起始 -> 完成一次内循环
        self._auto_remaining -= 1
        self._update_cycle_info()
        self._append_log(f"[自动] 完成一次内循环，本组剩余 {self._auto_remaining}\n")
        if self._auto_remaining > 0:
            if self._auto_ystep == 0:
                # Y 步进为 0：不移动 Y，直接开始下一次内循环
                self._auto_leg = "end"
                self.sender.send_command(f"x={fmt_pos(X_END)}")
                self._wait_target("X", X_END)
                return True
            # 下一次内循环之前，Y 轴按配置方向步进
            y_target = self.positions["Y"] + Y_STEP_DIR * self._auto_ystep
            if not (AXIS_LIMITS["Y"][0] <= y_target <= AXIS_LIMITS["Y"][1]):
                self._auto_abort(
                    f"Y 步进后目标 {fmt_pos(y_target)} 超出行程 "
                    f"[{fmt_pos(AXIS_LIMITS['Y'][0])}, {fmt_pos(AXIS_LIMITS['Y'][1])}]")
                return False
            self._auto_leg = "ystep"
            sign = "+" if Y_STEP_DIR > 0 else "-"
            self._append_log(f"[自动] Y 步进 {sign}{fmt_pos(self._auto_ystep)} -> {fmt_pos(y_target)}\n")
            self.sender.send_command(
                f"y{sign}{fmt_pos(self._auto_ystep)}")
            self._wait_target("Y", y_target, retry_timeout_ms=Y_TIMEOUT_MS)
            return True
        # 本组内循环全部完成
        if self._outer_remaining > 1:
            # 还有大循环: Y 回到起始位置，再重复整组
            self._outer_remaining -= 1
            self._update_cycle_info()
            if not (AXIS_LIMITS["Y"][0] <= self._y_start <= AXIS_LIMITS["Y"][1]):
                self._auto_abort(f"Y 起始位置 {fmt_pos(self._y_start)} 超出行程")
                return False
            self._auto_leg = "yback"
            self._append_log(
                f"[自动] 本组完成，Y 回到起始位置 {fmt_pos(self._y_start)}"
                f"（大循环剩余 {self._outer_remaining}）\n")
            self.sender.send_command(f"y={fmt_pos(self._y_start)}")
            self._wait_target("Y", self._y_start, retry_timeout_ms=Y_TIMEOUT_MS)
            return True
        # 全部完成
        self.sender.cancel_motion()
        self._auto_active = False
        self._auto_mode = None
        self._outer_remaining = 0
        self.cycle_info_var.set("")
        self.eta_var.set("")
        self._append_log("[自动] 全部循环完成\n")
        self._play_finish_sound()
        return False

    def _play_finish_sound(self):
        """循环完成提示音（Windows MCI 播放 MP3，异步不阻塞）"""
        try:
            winmm = ctypes.windll.winmm
            alias = "cycle_finish"
            winmm.mciSendStringW(f"close {alias}", None, 0, None)
            if winmm.mciSendStringW(f'open "{FINISH_SOUND}" alias {alias}', None, 0, None) == 0:
                winmm.mciSendStringW(f"play {alias}", None, 0, None)
            else:
                self._append_log(f"[提示] 音效文件无法播放: {FINISH_SOUND}\n")
        except Exception as e:
            self._append_log(f"[提示] 音效播放失败: {e}\n")

    def _refresh_position(self, axis: str):
        self.pos_labels[axis].config(text=fmt_pos(self.positions[axis]))

    # ---------- UV 灯 / 滚子 ----------

    def _toggle_uv(self):
        effective = self._uv_pending if self._uv_pending is not None else self.uv_on
        self._set_uv(not effective)

    def _set_uv(self, on: bool):
        """D 是切换而非设值；上条指令未确认时只记录最新目标，不重复切换。"""
        self._uv_deferred = on
        self._send_deferred_uv()

    def _send_deferred_uv(self):
        if self._uv_pending is not None or self._uv_deferred is None:
            return
        on, self._uv_deferred = self._uv_deferred, None
        if self.sender.connected and self.uv_on != on and self.sender.send_command(CMD_UV_LAMP):
            self._uv_pending = on

    def _auto_uv_enabled(self):
        return self.auto_uv_outbound_var.get() or self.auto_uv_return_var.get()

    def _auto_uv_update(self):
        self._auto_uv_position_check(self.positions["X"])

    def _auto_uv_position_check(self, x: float):
        outbound = self.auto_uv_outbound_var.get()
        returning = self.auto_uv_return_var.get()
        if not (outbound or returning):
            return  # 两项都关闭时不接管手动 UV。
        if not self._auto_active:
            return
        leg = self._auto_leg
        if leg in ("wait_after_pass_stop", "server_flash_offset", "server_flash_pause") or self._flash_pausing:
            # 两程都选时延续去程灯状态；单程模式在终点停顿时关灯。
            if not (outbound and returning):
                self._set_uv(False)
        elif leg == "end":
            self._set_uv(outbound and x >= self._uv_dist)
        elif leg in ("pass_return_home", "home"):
            self._set_uv(returning and x >= self._uv_dist)
        else:
            self._set_uv(False)

    def _auto_uv_toggled(self):
        if self._auto_uv_enabled():
            self._auto_uv_update()
        else:
            self._set_uv(False)

    def _toggle_roller(self):
        self.sender.send_command(CMD_ROLLER)
        self.roller_on = not self.roller_on
        self.roller_btn.config(text=f"滚子: {'运行' if self.roller_on else '停止'}")

    def _emergency_stop(self):
        """强制停止打印：发送 q，清空服务器任务状态并解锁所有轴。"""
        self._abort_encoder_reset("用户停止/急停")
        self._maintenance_pending.clear()
        self._clear_pass_preview()
        self.sender.send_urgent(CMD_ESTOP)
        self._auto_active = False
        self._auto_mode = None
        self._auto_leg = "stopped"
        self._outer_remaining = 0
        self._layer_listening = False
        self._active_layer = 0
        self._job_current_layer = 0
        self._job_total_layers = 0
        self._pass_current = 0
        self._pass_total = 0
        self._pending.clear()
        self._cancel_all_axis_retries()
        self._cancel_flash_pause()
        self._reset_workflow_pause()
        self._set_press_ink_repeat(False)
        self.event_queue.clear()
        self.event_list.delete(0, "end")
        self.event_count_var.set("0 条")
        self._update_job_progress()
        self._update_pass_progress()
        self.cycle_info_var.set("")
        self.eta_var.set("")
        self._y_start = 0.0
        self._unlock_all()
        if self._auto_uv_enabled():
            self._set_uv(False)
        self._append_log("[停止] 已发送 q，强制终止打印并清空任务事件\n")

    # ---------- 回调与日志 ----------

    def _on_sent(self, cmd: str):
        self._post_ui(self._append_log, f"[发送] {cmd}\n")

    def _on_status(self, frame: str, channel=None, received_at=None):
        """接收线程捕获时间/socket，主线程处理时不把旧 POS 当成新反馈。"""
        if received_at is None:
            received_at = time.monotonic()
        if channel is None:
            channel = self.sender.sock
        m = STATUS_PATTERN.fullmatch(frame)
        if not m:
            return
        x, y, z = float(m.group(1)), float(m.group(2)), float(m.group(3))
        uv, roller = int(m.group(6)) != 0, int(m.group(7)) != 0

        def update():
            if not self.sender.connected or channel is not self.sender.sock:
                return
            self._plc_status_socket = channel
            self.positions.update({"X": x, "Y": y, "Z": z})
            for axis in self.positions:
                self._refresh_position(axis)
            self.uv_on = uv
            if self._uv_pending == uv:
                self._uv_pending = None
            self.roller_on = roller
            self.uv_btn.config(text=f"UV 灯: {'开' if uv else '关'}")
            self.roller_btn.config(text=f"滚子: {'运行' if roller else '停止'}")
            self.last_report_var.set(
                f"最后上报: {time.strftime('%H:%M:%S')}  {frame}")
            if self._encoder_active():
                self._reset_workflow.position(x, received_at)
            else:
                # 先按收到 POS 时的运动段处理UV，再推进到位流程。
                # 否则回程最后一帧可能直接启动下一PASS，遗漏本次关灯。
                self._auto_uv_position_check(x)
                self._check_arrival()
                self._send_deferred_uv()
        self._post_ui(update)

    def _on_plc_response(self, response: str, channel=None):
        """显示 PLC 的 OK / ERR 回报；到位确认仍只由新 POS 驱动。"""
        def update():
            if not self.sender.connected or channel is not self.sender.sock:
                return
            self._append_log(f"[PLC 回报] {response}\n")
        self._post_ui(update)

    def _on_plc_motion_error(self, cmd, response, channel):
        def update():
            if not self.sender.connected or channel is not self.sender.sock:
                return
            reason = f"PLC 拒绝 {cmd}：{response}"
            if self._encoder_active():
                self._abort_encoder_reset(reason)
            elif self._auto_active:
                self._abort_pass_preview(reason)
        self._post_ui(update)

    def _on_state_change(self, connected: bool, msg: str):
        def update():
            current_connected = self.sender.connected
            self.status_var.set(msg)
            self._set_connection_color(self.connect_btn, current_connected)
            self._append_log(f"[状态] {msg}\n")
            if (self._encoder_active() and not self._reset_ready()):
                self._abort_encoder_reset("PLC 连接断开/切换")
            if not current_connected:
                self._plc_status_socket = None
                self._uv_pending = self._uv_deferred = None
                self._maintenance_pending.clear()
                # 断开后清空等待目标并解锁，避免卡死
                self._pending.clear()
                self._cancel_all_axis_retries()
                self._auto_active = False
                self._auto_mode = None
                self._outer_remaining = 0
                self._cancel_flash_pause()
                self._reset_workflow_pause()
                self.cycle_info_var.set("")
                self.eta_var.set("")
                self._unlock_all()
        self._post_ui(update)

    def _append_log(self, text: str):
        self.log_text.config(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _clear_log(self):
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    # ---------- HTTP 进度查询 API ----------

    def progress_snapshot(self) -> dict:
        """HTTP API 返回的当前打印/PASS 进度快照（供后台线程读取）。"""
        return {
            "auto_active": bool(self._auto_active),
            "paused": bool(self._workflow_paused),
            "mode": self._auto_mode,
            "state": self._auto_leg,
            "job_current_layer": self._job_current_layer,
            "job_total_layers": self._job_total_layers,
            "pass_current": self._pass_current,
            "pass_total": self._pass_total,
        }

    def _start_http_api(self):
        """在后台线程启动 HTTP 进度查询服务（失败不影响主程序）。"""
        self._http_server = None
        try:
            server = ThreadingHTTPServer(
                (HTTP_API_HOST, HTTP_API_PORT), make_progress_handler(self))
        except OSError as e:
            self._append_log(f"[HTTP] 进度 API 启动失败 {HTTP_API_HOST}:{HTTP_API_PORT}: {e}\n")
            return
        self._http_server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._append_log(
            f"[HTTP] 进度 API 已启动: http://{HTTP_API_HOST}:{HTTP_API_PORT}/progress\n")

    def _stop_http_api(self):
        if getattr(self, "_http_server", None) is not None:
            self._http_server.shutdown()
            self._http_server.server_close()
            self._http_server = None

    def _on_close(self):
        self._abort_encoder_reset("关闭窗口")
        self._timed_flash_done = None
        if self._timed_flash_after is not None:
            self._stop_timed_flash()
        self._finish_timed_flash(False)
        self._closing = True
        self._set_press_ink_repeat(False)
        self._stop_http_api()
        self.sender.disconnect()
        self.scan.close()
        self.destroy()


if __name__ == "__main__":
    app = MainWindow()
    app.mainloop()
