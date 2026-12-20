"""后台/被遮挡窗口无焦点截屏与操控模块（纯 ctypes Win32 API + UIA）。"""

from __future__ import annotations

import ctypes
import io
import sys
import time
from collections import deque
from ctypes import wintypes
from typing import Any

from PIL import Image, ImageStat

try:
    import mss  # type: ignore[import-not-found]
except Exception:  # pragma: no cover
    mss = None  # type: ignore[assignment]

from agyuse.dpi import POINT, RECT, Rect, enable_dpi_awareness
from agyuse.uia import submit_uia_sta

# 必须先锁定 DPI 感知，再按平台导入 uiautomation（非 Windows CI 跳过导入）
enable_dpi_awareness()
if sys.platform == "win32":
    import uiautomation as auto  # noqa: E402
else:
    auto = None  # type: ignore[assignment]

# PrintWindow flags
PW_DEFAULT = 0
PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2

# Extended window style
GWL_EXSTYLE = -20
WS_EX_LAYOUTRTL = 0x00400000


def is_rtl_window(hwnd: int) -> bool:
    """检测窗口是否启用 WS_EX_LAYOUTRTL（PrintWindow 在 RTL 窗口下可能产生水平镜像）。"""
    if not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = wintypes.LONG
        ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        return bool(ex_style & WS_EX_LAYOUTRTL)
    except Exception:
        return False

# GDI DIB constants
BI_RGB = 0
DIB_RGB_COLORS = 0

# ChildWindowFromPointEx flags
CWP_ALL = 0x0000
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004

# Window messages
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102

WHEEL_DELTA = 120

# Mouse wParam flags
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

# ShowWindow / SetWindowPos / AllowSetForegroundWindow constants
SW_SHOW = 5
SW_RESTORE = 9
ASFW_ANY = 0xFFFFFFFF
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040

# Window style constants
WS_EX_TOPMOST = 0x00000008

# MapVirtualKey mode
MAPVK_VK_TO_VSC = 0

# 扩展键集合（lParam bit 24）
EXTENDED_VKS: frozenset[int] = frozenset(
    {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5}
)

# 经典 Win32 可接收 WM_CHAR 的文本编辑子控件类名前缀
_CLASSIC_EDIT_PREFIXES = ("edit", "richedit", "scintilla")
_EDIT_CLASS_HINTS = _CLASSIC_EDIT_PREFIXES

# 现代框架非焦点不响应 PostMessage 的窗口类名/前缀集合（Chromium/Electron/UWP/WPF/WinUI/Qt/微信/Flutter/SDL）
MODERN_NON_POSTMESSAGE_PREFIXES = (
    "chrome_widgetwin_",
    "chrome_renderwidgethosthwnd",
    "applicationframewindow",
    "windows.ui.core.corewindow",
    "windows.ui.composition.",
    "microsoft.ui.content.",
    "hwndwrapper",
    "qt5",
    "qt6",
    "qwidget",
    "wechat",
    "weixin",
    "flutterview",
    "sdl_app",
)


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class RGBQUAD(ctypes.Structure):
    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", RGBQUAD * 1),
    ]


_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
WNDENUMPROC = _WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _configure_win32_prototypes() -> None:
    """配置 ctypes Win32 API 签名，避免 64 位句柄截断。"""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    try:
        user32.IsHungAppWindow.argtypes = [wintypes.HWND]
        user32.IsHungAppWindow.restype = wintypes.BOOL
    except AttributeError:
        pass
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
    user32.ScreenToClient.restype = wintypes.BOOL
    user32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, POINT, wintypes.UINT]
    user32.ChildWindowFromPointEx.restype = wintypes.HWND
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    user32.AllowSetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD


if sys.platform == "win32" and hasattr(ctypes, "windll"):
    _configure_win32_prototypes()


def _is_valid_window(hwnd: int) -> bool:
    if not isinstance(hwnd, int) or hwnd <= 0:
        return False
    return bool(ctypes.windll.user32.IsWindow(hwnd))


def _is_hung_window(hwnd: int) -> bool:
    """安全探测窗口是否无响应（挂起），异常、接口不可用或 Mock 未配置时返回 False。"""
    if not isinstance(hwnd, int) or hwnd <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        fn = getattr(user32, "IsHungAppWindow", None)
        if fn is None:
            return False
        res = fn(hwnd)
        if isinstance(res, (bool, int)):
            return bool(res)
        return False
    except Exception:
        return False


def _make_lparam(x: int, y: int) -> int:
    """将客户区 (x, y) 坐标打包为 Win32 LPARAM（低 16 位 x，高 16 位 y）。"""
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _extract_image_from_bitmap(
    mem_dc: int,
    hbmp: int,
    width: int,
    height: int,
) -> Image.Image | None:
    """通过 GetDIBits 从内存位图提取 RGB 图像。"""
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    buf_size = width * height * 4
    buf = ctypes.create_string_buffer(buf_size)
    lines = ctypes.windll.gdi32.GetDIBits(
        mem_dc,
        hbmp,
        0,
        height,
        buf,
        ctypes.byref(bmi),
        DIB_RGB_COLORS,
    )
    if lines == 0:
        return None
    return Image.frombuffer("RGB", (width, height), buf.raw, "raw", "BGRX", 0, 1).copy()


def _is_all_black(img: Image.Image) -> bool:
    """判断 RGB 图像是否全黑（getbbox 为 None 表示所有像素均为 (0,0,0)）。"""
    return img.getbbox() is None


def is_blank_or_black_frame(
    img: Image.Image,
    *,
    max_luma_cutoff: int = 3,
    std_cutoff: float = 0.5,
) -> bool:
    """极速检测 PrintWindow 产生的死黑或全透明坏帧（不误判正常暗黑模式应用或纯白帧）。"""
    if img is None or img.width <= 0 or img.height <= 0:
        return True

    target_w = min(32, max(1, img.width))
    target_h = min(32, max(1, img.height))

    # 若携带 Alpha 通道且缩略采样后全透明，则视为坏帧
    if "A" in img.getbands():
        alpha = img.getchannel("A")
        alpha_sample = alpha
        try:
            if alpha.size != (target_w, target_h):
                alpha_sample = alpha.resize((target_w, target_h), Image.Resampling.NEAREST)
            alpha_min_max = ImageStat.Stat(alpha_sample).extrema[0]
            if alpha_min_max[1] <= 0:
                return True
        finally:
            if alpha_sample is not alpha:
                alpha_sample.close()
            alpha.close()

    gray = img.convert("L")
    sample = gray
    try:
        if gray.size != (target_w, target_h):
            sample = gray.resize((target_w, target_h), Image.Resampling.NEAREST)
        stat = ImageStat.Stat(sample)
        _min_val, max_val = stat.extrema[0]
        mean_val = float(stat.mean[0])
        std_val = float(stat.stddev[0])
    finally:
        if sample is not gray:
            sample.close()
        gray.close()

    if max_val <= max_luma_cutoff:
        return True
    if mean_val <= max(2.0, float(max_luma_cutoff)) and std_val < std_cutoff:
        return True
    return False


def _capture_foreground_rect_mss(left: int, top: int, width: int, height: int) -> Image.Image | None:
    """使用 mss 截取前台未最小化窗口物理矩形区域的真实桌面合成画面。"""
    if mss is None or width <= 0 or height <= 0:
        return None
    try:
        factory = getattr(mss, "mss", None) or getattr(mss, "MSS", None)
        if factory is None:
            return None
        with factory() as sct:
            shot = sct.grab(
                {
                    "left": int(left),
                    "top": int(top),
                    "width": int(width),
                    "height": int(height),
                }
            )
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        return None


def capture_window_image(hwnd: int) -> Image.Image | None:
    """使用 Win32 PrintWindow 抓取后台/被遮挡窗口原始 RGB 图像（零 JPEG 编解码开销）。

    优先使用 PW_RENDERFULLCONTENT(2)，若失败或检测到死黑坏帧则降级为 PW_DEFAULT(0)；
    若两次 PrintWindow 均为坏帧（或失败）且窗口当前处于前台未最小化，则回退使用 mss 抓取其物理矩形。
    若窗口无效、已最小化或仍无法获取有效画面，返回 None。
    """
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    if not _is_valid_window(hwnd):
        return None
    if _is_hung_window(hwnd):
        return None
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return None
    # RTL 布局窗口下 PrintWindow 可能产生水平镜像，返回 None 降级为屏幕截图
    if is_rtl_window(hwnd):
        return None

    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return None

    hdc_screen = 0
    mem_dc = 0
    hbmp = 0
    old_bmp = 0
    img: Image.Image | None = None

    try:
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            return None
        mem_dc = gdi32.CreateCompatibleDC(hdc_screen)
        if not mem_dc:
            return None
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        if not hbmp:
            return None
        old_bmp = gdi32.SelectObject(mem_dc, hbmp)

        for flag in (PW_RENDERFULLCONTENT, PW_DEFAULT):
            ok = bool(user32.PrintWindow(hwnd, mem_dc, flag))
            if not ok:
                continue
            candidate = _extract_image_from_bitmap(mem_dc, hbmp, width, height)
            if candidate is None:
                continue
            if not is_blank_or_black_frame(candidate):
                img = candidate
                break
            # 立即释放被丢弃的黑帧/坏帧内存，防止大图重试泄漏
            candidate.close()
    except Exception:
        return None
    finally:
        if mem_dc and old_bmp:
            gdi32.SelectObject(mem_dc, old_bmp)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hdc_screen:
            user32.ReleaseDC(0, hdc_screen)

    if img is None:
        try:
            fg_hwnd = user32.GetForegroundWindow()
            if fg_hwnd == hwnd and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                img = _capture_foreground_rect_mss(rect.left, rect.top, width, height)
        except Exception:
            img = None

    return img


def capture_window_jpeg(
    hwnd: int,
    max_dim: int = 960,
    quality: int = 72,
) -> tuple[bytes, list[int]] | None:
    """复用 capture_window_image 抓取后台/被遮挡窗口画面，缩放并编码为 JPEG。"""
    img = capture_window_image(hwnd)
    if img is None:
        return None

    try:
        w, h = img.size
        if max_dim > 0 and max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
            resized = img.resize(new_size, Image.Resampling.LANCZOS)
            img.close()
            img = resized

        jpeg_quality = max(1, min(95, int(quality)))
        out = io.BytesIO()
        try:
            img.save(out, format="JPEG", quality=jpeg_quality, optimize=True)
            return out.getvalue(), [img.size[0], img.size[1]]
        finally:
            out.close()
    finally:
        img.close()


capture_window_printwindow = capture_window_jpeg


def _short_role(control_type_name: str) -> str:
    return control_type_name.removesuffix("Control") if control_type_name else "Unknown"


def _node_attr(ref_node: Any, key: str, default: Any = None) -> Any:
    if ref_node is None:
        return default
    if isinstance(ref_node, dict):
        return ref_node.get(key, default)
    return getattr(ref_node, key, default)


def _node_center_phys(ref_node: Any) -> tuple[int, int] | None:
    rect = _node_attr(ref_node, "physical_rect")
    if rect is None:
        return None
    if isinstance(rect, Rect):
        return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        return (int(rect[0]) + int(rect[2])) // 2, (int(rect[1]) + int(rect[3])) // 2
    return None


def _find_uia_control_for_node(
    hwnd: int,
    ref_node: Any,
    max_depth: int = 12,
    max_visits: int = 800,
    time_budget_sec: float = 1.5,
) -> Any | None:
    """从目标窗口 HWND 根节点遍历 UIA 树定位匹配 ref_node 的控件（不依赖前台遮挡状态）。"""
    root = auto.ControlFromHandle(hwnd)
    if root is None:
        return None

    target_role = str(_node_attr(ref_node, "role", "") or "").strip()
    target_name = str(_node_attr(ref_node, "name", "") or "").strip()
    target_aid = str(_node_attr(ref_node, "automation_id", "") or "").strip()
    target_center = _node_center_phys(ref_node)

    best_ctrl = None
    best_score = 0
    deadline = time.monotonic() + max(0.2, time_budget_sec)
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    visited = 0

    while queue and visited < max_visits and time.monotonic() < deadline:
        ctrl, depth = queue.popleft()
        visited += 1
        try:
            role = _short_role(ctrl.ControlTypeName or "")
            name = (ctrl.Name or "").strip()
            aid = (ctrl.AutomationId or "").strip()

            role_ok = (not target_role) or (role == target_role)
            if role_ok:
                score = 0
                if target_role and role == target_role:
                    score += 20
                if target_aid and aid == target_aid:
                    score += 100
                if target_name and name == target_name:
                    score += 60

                if target_center is not None:
                    br = ctrl.BoundingRectangle
                    if br is not None and br.width() > 0 and br.height() > 0:
                        cx = (int(br.left) + int(br.right)) // 2
                        cy = (int(br.top) + int(br.bottom)) // 2
                        dist = abs(cx - target_center[0]) + abs(cy - target_center[1])
                        if dist <= 10:
                            score += 50
                        elif dist <= 32:
                            score += 25

                if score > best_score:
                    best_score = score
                    best_ctrl = ctrl
                    # 高置信度直接提前返回
                    if score >= 150 or (target_aid and score >= 120):
                        return best_ctrl

            if depth < max_depth:
                for ch in ctrl.GetChildren():
                    queue.append((ch, depth + 1))
        except Exception:
            continue

    return best_ctrl if best_score >= 50 else None


def _background_click_uia_in_sta(hwnd: int, ref_node: Any) -> bool:
    ctrl = _find_uia_control_for_node(hwnd, ref_node)
    if ctrl is None:
        return False

    for getter, action in (
        ("GetInvokePattern", "Invoke"),
        ("GetTogglePattern", "Toggle"),
        ("GetSelectionItemPattern", "Select"),
    ):
        try:
            pattern = getattr(ctrl, getter)()
            if pattern is not None:
                getattr(pattern, action)()
                return True
        except Exception:
            continue
    return False


def background_click_uia(hwnd: int, ref_node: Any, timeout: float = 1.5) -> bool:
    """优先通过 UIA Pattern（Invoke / Toggle / SelectionItem）在后台完成无焦点点击。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd) or ref_node is None or auto is None:
        return False

    try:
        return bool(submit_uia_sta(_background_click_uia_in_sta, hwnd, ref_node, timeout=timeout))
    except Exception:
        return False


def _resolve_child_window_at_screen_point(
    hwnd: int,
    phys_x: int,
    phys_y: int,
    max_depth: int = 16,
) -> tuple[int, POINT]:
    """将屏幕物理坐标逐层解析到命中的最深子控件及对应客户区坐标。"""
    user32 = ctypes.windll.user32
    target_hwnd = hwnd
    pt = POINT(int(phys_x), int(phys_y))
    user32.ScreenToClient(target_hwnd, ctypes.byref(pt))

    flags = CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT
    for _ in range(max_depth):
        child = user32.ChildWindowFromPointEx(target_hwnd, pt, flags)
        if not child or child == target_hwnd or not user32.IsWindow(child):
            break
        next_pt = POINT(int(phys_x), int(phys_y))
        if not user32.ScreenToClient(child, ctypes.byref(next_pt)):
            break
        target_hwnd = int(child)
        pt = next_pt

    return target_hwnd, pt


def background_click_postmessage(
    hwnd: int,
    phys_x: int,
    phys_y: int,
    button: str = "left",
) -> bool:
    """通过 ScreenToClient + ChildWindowFromPointEx + PostMessageW 发送后台鼠标点击。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd):
        return False

    if _is_modern_non_postmessage_class(_get_class_name(hwnd)):
        return False

    user32 = ctypes.windll.user32
    target_hwnd, client_pt = _resolve_child_window_at_screen_point(hwnd, phys_x, phys_y)
    if target_hwnd != hwnd and _is_modern_non_postmessage_class(_get_class_name(target_hwnd)):
        return False

    lparam = _make_lparam(client_pt.x, client_pt.y)

    btn = (button or "left").strip().lower()
    if btn == "right":
        down_msg, up_msg, down_wparam = WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON
    elif btn == "middle":
        down_msg, up_msg, down_wparam = WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON
    else:
        down_msg, up_msg, down_wparam = WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON

    user32.PostMessageW(target_hwnd, WM_MOUSEMOVE, 0, lparam)
    ok_down = bool(user32.PostMessageW(target_hwnd, down_msg, down_wparam, lparam))
    time.sleep(0.01)
    ok_up = bool(user32.PostMessageW(target_hwnd, up_msg, 0, lparam))
    return ok_down and ok_up


def background_scroll_postmessage(
    hwnd: int,
    phys_x: int,
    phys_y: int,
    dy: int = 0,
    dx: int = 0,
) -> bool:
    """通过定位最深子控件并 PostMessageW(WM_MOUSEWHEEL / WM_MOUSEHWHEEL) 发送后台滚轮事件。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd) or _is_hung_window(hwnd):
        return False

    if _is_modern_non_postmessage_class(_get_class_name(hwnd)):
        return False

    dy_val = int(dy)
    dx_val = int(dx)
    if dy_val == 0 and dx_val == 0:
        return False

    user32 = ctypes.windll.user32
    target_hwnd, _client_pt = _resolve_child_window_at_screen_point(hwnd, phys_x, phys_y)
    if target_hwnd != hwnd and _is_modern_non_postmessage_class(_get_class_name(target_hwnd)):
        return False

    # WM_MOUSEWHEEL / WM_MOUSEHWHEEL 的 lParam 规范为屏幕物理坐标
    lparam = _make_lparam(phys_x, phys_y)
    all_ok = True
    if dy_val != 0:
        delta_y = dy_val * WHEEL_DELTA
        wparam_y = (delta_y & 0xFFFF) << 16
        if not bool(user32.PostMessageW(target_hwnd, WM_MOUSEWHEEL, wparam_y, lparam)):
            all_ok = False
    if dx_val != 0:
        delta_x = dx_val * WHEEL_DELTA
        wparam_x = (delta_x & 0xFFFF) << 16
        if not bool(user32.PostMessageW(target_hwnd, WM_MOUSEHWHEEL, wparam_x, lparam)):
            all_ok = False
    return all_ok


def _get_class_name(hwnd: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        length = ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        if isinstance(length, int) and length > 0:
            return buf.value[:length]
    except Exception:
        pass
    return ""


def _is_modern_non_postmessage_class(cls_name: str) -> bool:
    c = (cls_name or "").strip().lower()
    if not c:
        return False
    return any(c == p or c.startswith(p) for p in MODERN_NON_POSTMESSAGE_PREFIXES)


def _is_classic_edit_class(cls_name: str) -> bool:
    c = (cls_name or "").strip().lower()
    if not c:
        return False
    return c == "edit" or c.startswith(("richedit", "scintilla"))


def _find_edit_child_hwnd(hwnd: int) -> int:
    """在目标窗口下查找可接收文本输入的经典编辑子控件，找不到则回退返回 hwnd 本身。"""
    user32 = ctypes.windll.user32
    if _is_classic_edit_class(_get_class_name(hwnd)):
        return hwnd

    enum_fn = getattr(user32, "EnumChildWindows", None)
    if not callable(enum_fn):
        return hwnd

    found: list[int] = []

    def _cb(child_hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(child_hwnd):
            if _is_classic_edit_class(_get_class_name(child_hwnd)):
                found.append(int(child_hwnd))
                return False
        return True

    try:
        enum_fn(hwnd, WNDENUMPROC(_cb), 0)
    except Exception:
        return hwnd
    return found[0] if found else hwnd


def _background_uia_set_value_in_sta(
    hwnd: int,
    ref_node: Any,
    text: str,
    clear_before_typing: bool = False,
) -> bool:
    ctrl = _find_uia_control_for_node(hwnd, ref_node)
    if ctrl is None:
        return False
    vp = ctrl.GetValuePattern()
    if vp is None or vp.IsReadOnly:
        return False
    # ValuePattern.SetValue 为全量替换；未要求清空且控件当前非空时禁止覆盖原内容
    if not clear_before_typing and (vp.Value or ""):
        return False
    vp.SetValue(text)
    actual = (vp.Value or "").replace("\r\n", "\n")
    expected = text.replace("\r\n", "\n")
    return actual == expected


def _try_background_uia_set_value(
    hwnd: int,
    ref_node: Any,
    text: str,
    clear_before_typing: bool = False,
    timeout: float = 1.5,
) -> bool:
    """在不依赖前台遮挡状态下，尝试通过 UIA ValuePattern.SetValue 直接写入文本。"""
    if ref_node is None or auto is None:
        return False
    if bool(_node_attr(ref_node, "is_password", False)) or bool(_node_attr(ref_node, "readonly", False)):
        return False
    role = str(_node_attr(ref_node, "role", "") or "")
    if role and role not in {"Edit", "Document", "ComboBox"}:
        return False
    if not clear_before_typing and bool(_node_attr(ref_node, "value", "")):
        return False

    try:
        return bool(
            submit_uia_sta(
                _background_uia_set_value_in_sta,
                hwnd,
                ref_node,
                text,
                clear_before_typing,
                timeout=timeout,
            )
        )
    except Exception:
        return False


def background_type(
    hwnd: int,
    text: str,
    ref_node: Any = None,
    clear_before_typing: bool = False,
    press_enter: bool = False,
) -> tuple[bool, str]:
    """后台无焦点文本输入：优先 UIA ValuePattern.SetValue，其次 PostMessageW(WM_CHAR)，支持原子清空与回车。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd):
        return False, "invalid_hwnd"
    if text is None:
        return False, "invalid_text"

    target_hwnd = hwnd
    center = _node_center_phys(ref_node)
    if center is not None:
        target_hwnd, _ = _resolve_child_window_at_screen_point(hwnd, center[0], center[1])
    else:
        target_hwnd = _find_edit_child_hwnd(hwnd)

    if ref_node is not None and _try_background_uia_set_value(
        hwnd,
        ref_node,
        text,
        clear_before_typing=clear_before_typing,
    ):
        if press_enter:
            background_key(target_hwnd, 0x0D)
        return True, "uia_value"

    root_cls = _get_class_name(hwnd)
    target_cls = _get_class_name(target_hwnd)
    if _is_modern_non_postmessage_class(root_cls) or _is_modern_non_postmessage_class(target_cls):
        return False, "modern_window_postmessage_unsupported"
    if target_cls and not _is_classic_edit_class(target_cls):
        return False, "non_classic_edit_control"

    user32 = ctypes.windll.user32
    if clear_before_typing:
        # EM_SETSEL (0x00B1) 全选 + WM_CLEAR (0x0303) 清空
        user32.PostMessageW(target_hwnd, 0x00B1, 0, -1)
        user32.PostMessageW(target_hwnd, 0x0303, 0, 0)

    if text == "":
        if press_enter:
            background_key(target_hwnd, 0x0D)
        return True, "postmessage_char"

    normalized = text.replace("\r\n", "\n").replace("\n", "\r")
    utf16 = normalized.encode("utf-16-le")
    all_ok = True
    for i in range(0, len(utf16), 2):
        code_unit = int.from_bytes(utf16[i : i + 2], "little")
        if not user32.PostMessageW(target_hwnd, WM_CHAR, code_unit, 1):
            all_ok = False
            break
    if all_ok and press_enter:
        background_key(target_hwnd, 0x0D)
    return (True, "postmessage_char") if all_ok else (False, "postmessage_failed")


def background_key(hwnd: int, vk: int) -> bool:
    """通过 PostMessageW(WM_KEYDOWN / WM_KEYUP) 向后台窗口发送单个虚拟键。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd) or _is_hung_window(hwnd):
        return False
    if not isinstance(vk, int) or vk <= 0 or vk > 0xFF:
        return False
    if _is_modern_non_postmessage_class(_get_class_name(hwnd)):
        return False

    target_hwnd = hwnd
    # 浏览器前进/后退导航键（VK_BROWSER_BACK=0xA6 / VK_BROWSER_FORWARD=0xA7）直达容器窗口；
    # 其余按键在经典 Win32 容器下优先定位内部可编辑子控件（并二次校验子句柄非 modern 类）。
    if vk not in (0xA6, 0xA7):
        resolved = _find_edit_child_hwnd(hwnd)
        if resolved and resolved != hwnd:
            if _is_modern_non_postmessage_class(_get_class_name(resolved)):
                return False
            target_hwnd = resolved

    user32 = ctypes.windll.user32
    scan = int(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFF
    ext = 1 if vk in EXTENDED_VKS else 0
    lparam_down = 1 | (scan << 16) | (ext << 24)
    lparam_up = 1 | (scan << 16) | (ext << 24) | (1 << 30) | (1 << 31)

    ok_down = bool(user32.PostMessageW(target_hwnd, WM_KEYDOWN, vk, lparam_down))
    time.sleep(0.01)
    ok_up = bool(user32.PostMessageW(target_hwnd, WM_KEYUP, vk, lparam_up))
    return ok_down and ok_up


def focus_window_smooth(hwnd: int) -> bool:
    """可靠地将目标窗口恢复并置前，绕过 Windows SetForegroundWindow 限制。"""
    enable_dpi_awareness()
    if not _is_valid_window(hwnd) or _is_hung_window(hwnd):
        return False

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    if user32.GetForegroundWindow() == hwnd and not user32.IsIconic(hwnd):
        return True

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    elif not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_SHOW)

    user32.AllowSetForegroundWindow(ASFW_ANY)
    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True

    # 兜底 1：临时 AttachThreadInput 合并输入队列后置前（若前景窗口已挂起则禁止附加输入队列）
    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd and _is_hung_window(int(fg_hwnd)):
        return False
    fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
    cur_tid = int(kernel32.GetCurrentThreadId())
    target_tid = int(user32.GetWindowThreadProcessId(hwnd, None))

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

        user32.BringWindowToTop(hwnd)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)

    if user32.GetForegroundWindow() == hwnd:
        return True

    # 兜底 2：临时 TOPMOST 抬升再按原置顶状态恢复，避免破坏原本置顶窗口的 WS_EX_TOPMOST
    ex_style = 0
    try:
        raw_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if isinstance(raw_style, int):
            ex_style = raw_style
    except Exception:
        ex_style = 0
    was_topmost = bool(ex_style & WS_EX_TOPMOST)

    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
    if not was_topmost:
        user32.SetWindowPos(
            hwnd,
            HWND_NOTOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
        )
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.03)
    return bool(user32.GetForegroundWindow() == hwnd)
