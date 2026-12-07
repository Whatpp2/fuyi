"""游戏全屏兼容性检测（只读）。

原则：**绝不修改游戏目录**——不复制/删除任何 DLL、不写 dgVoodoo.conf、不发送按键。
只做三件事：
1) 记录用户添加的游戏（只存 exe 路径）；
2) 检测游戏目录里是否已有 dgVoodoo2 的 DLL / 配置（只读）；
3) 生成一段操作指引文字，让用户自己决定怎么装。

真独占全屏的完整解决方案（安装 dgVoodoo2）由用户手动完成，本工具不代劳。
"""

import ctypes
import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# 游戏目录里可能出现过的 dgVoodoo2 文件（只用于检测，不写入、不删除）
DGVOODOO_FILES = ("ddraw.dll", "d3d9.dll", "d3d8.dll", "dgVoodoo.conf")


@dataclass(init=False)
class GameInfo:
    name: str
    path: str
    api: str = "D3D9"

    def __init__(self, name: str, path: str, api: str = "D3D9"):
        self.name = name
        self.path = path
        self.api = api


class GameFixer:
    """游戏列表 + 只读兼容性检测。"""

    def __init__(self, config_dir: Path):
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.games_file = self.config_dir / "games.json"
        self.games: list[GameInfo] = []
        self._load_games()

    # ---------- 列表（只写本工具自己的配置文件） ----------
    def _load_games(self):
        try:
            if not self.games_file.exists():
                return
            data = json.loads(self.games_file.read_text(encoding="utf-8"))
            self.games = [
                GameInfo(g.get("name", ""), g.get("path", ""), g.get("api", "D3D9"))
                for g in data
                if g.get("path")
            ]
        except Exception:
            log.exception("读取游戏列表失败")
            self.games = []

    def _save_games(self):
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            payload = [{"name": g.name, "path": g.path, "api": g.api} for g in self.games]
            self.games_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            log.exception("保存游戏列表失败")

    def add_game(self, name: str, exe_path: str, api: str = "D3D9") -> bool:
        if not Path(exe_path).exists():
            return False
        if any(Path(g.path).resolve() == Path(exe_path).resolve() for g in self.games):
            return False
        self.games.append(GameInfo(name or Path(exe_path).stem, exe_path, api))
        self._save_games()
        return True

    def remove_game(self, exe_path: str) -> bool:
        before = len(self.games)
        self.games = [
            g for g in self.games if Path(g.path).resolve() != Path(exe_path).resolve()
        ]
        if len(self.games) != before:
            self._save_games()
            return True
        return False

    # ---------- 只读检测 ----------
    def detect_files(self, game_info: GameInfo) -> dict:
        """检测游戏目录里已有的 dgVoodoo2 文件（不写入、不删除）。"""
        exe = Path(game_info.path)
        game_dir = exe.parent
        found = [n for n in DGVOODOO_FILES if (game_dir / n).exists()]
        return {
            "dir": str(game_dir),
            "exists": exe.exists(),
            "files": found,
            "installed": bool(found),
        }

    def check_game_status(self, game_info: GameInfo) -> bool:
        """游戏目录里是否已有 dgVoodoo2（ddraw.dll / d3d9.dll）。"""
        return any(self.detect_files(game_info)["files"][:2])

    def guidance_text(self, game_info: GameInfo) -> str:
        """生成操作指引（纯文字，本工具不做任何写入）。"""
        info = self.detect_files(game_info)
        lines = [
            f"游戏：{game_info.name}",
            f"目录：{info['dir']}",
            "",
            "【重要】翻译贴字层只能显示在「窗口化 / 无边框窗口」的游戏上。",
            "真独占全屏（画面独占显卡输出，Windows 合成器被绕过）时，",
            "任何普通置顶窗口都画不上去——这不是本工具的问题，是系统限制。",
            "",
        ]
        if info["files"]:
            lines.append("检测到游戏目录已有：" + "、".join(info["files"]))
            lines.append("如果这是你自己装的 dgVoodoo2，说明可能已在转窗口化；")
            lines.append("若仍看不到译文，请在游戏里切到窗口化/无边框（见下）。")
        else:
            lines.append("游戏目录里没有 dgVoodoo2 文件。")
        lines += [
            "",
            "让译文显示出来，按顺序试：",
            "1. 游戏内设置 → 显示/画面 → 选「窗口」或「无边框窗口（Borderless）」；",
            "2. 右键游戏 exe（或快捷方式）→ 属性 → 兼容性 → 勾选「禁用全屏优化」；",
            "3. 还不行就装 dgVoodoo2 / 用 Borderless Gaming 把游戏转成无边框窗口；",
            "4. 重开游戏，按 F8 开实时翻译。",
            "",
            "本工具不会改动游戏文件，以上都需要你自己操作。",
            "",
            "（可选）dgVoodoo2 手动步骤：退出游戏 → 下载 dgVoodoo2 → 解压后把",
            "MS\\x86\\ 下的 ddraw.dll（D3D9 游戏用 d3d9.dll）和 dgVoodooCpl.exe 复制到",
            "游戏 exe 目录 → 用 dgVoodooCpl 勾「Disable Alt+Enter」并存 dgVoodoo.conf → 重进游戏。",
        ]
        return "\n".join(lines)


def auto_detect_game() -> tuple[str, str, str] | None:
    """自动检测前台窗口的游戏 exe 路径（只读）。"""
    try:
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return None

        buf = ctypes.create_unicode_buffer(512)
        u.GetWindowTextW(hwnd, buf, 512)
        title = buf.value
        if not title or "浮译" in title:
            return None

        pid = ctypes.c_ulong()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h_process = k.OpenProcess(0x1000, False, pid.value)
        if not h_process:
            return None

        try:
            path_buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if k.QueryFullProcessImageNameW(h_process, 0, path_buf, ctypes.byref(size)):
                exe_path = path_buf.value
                api = "DirectDraw" if "game" in exe_path.lower() else "D3D9"
                return title, exe_path, api
        finally:
            k.CloseHandle(h_process)
    except Exception:
        log.debug("自动检测游戏失败", exc_info=True)
    return None
