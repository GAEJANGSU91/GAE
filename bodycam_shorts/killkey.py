"""KILL 버튼: 정한 키를 누르면 화면 왼쪽 위에 KILL 을 띄우고 누른 시각을 기록한다 (Windows)."""
import ctypes
import json
import time
import tkinter as tk

from shorts import CONFIG, KILL_LOG, load_config

SHOW_MS, POLL_MS = 1200, 20
ESC = 0x1B
# 창을 클릭하는 왼쪽/오른쪽 버튼, 그리고 좌우 구분 키와 겹치는 Shift/Ctrl/Alt 통합 코드는 제외
SKIP = {0x01, 0x02, 0x10, 0x11, 0x12}
MOUSE = {0x04: "마우스 휠 버튼", 0x05: "마우스 옆 버튼 1", 0x06: "마우스 옆 버튼 2"}
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x6F, 0xA3, 0xA5}

user32 = ctypes.windll.user32


def is_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def key_name(vk):
    if vk in MOUSE:
        return MOUSE[vk]
    code = user32.MapVirtualKeyW(vk, 0) << 16 | (1 << 24 if vk in EXTENDED else 0)
    buf = ctypes.create_unicode_buffer(64)
    return buf.value if user32.GetKeyNameTextW(code, buf, 64) else f"키 {vk}"


def save_key(vk, name):
    data = json.loads(CONFIG.read_text("utf-8-sig")) if CONFIG.exists() else {}
    data.update(kill_key=vk, kill_key_name=name)
    CONFIG.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


class App:
    def __init__(self):
        cfg = load_config()
        self.key, self.name = cfg["kill_key"], cfg["kill_key_name"]
        self.was_down, self.choosing, self.held, self.hide_job = True, False, set(), None

        self.root = tk.Tk()
        self.root.title("Bodycam KILL 버튼")
        self.root.resizable(False, False)
        self.label = tk.Label(self.root, font=("Malgun Gothic", 14), padx=30, pady=16)
        self.label.pack()
        self.button = tk.Button(self.root, text="키 바꾸기", font=("Malgun Gothic", 11), command=self.choose)
        self.button.pack(pady=(0, 16))
        self.show_key()

        # 게임에서 포커스를 뺏지 않고 클릭도 통과하는 표시 창. 숨길 때는 투명하게만 만든다.
        k = self.root.winfo_screenheight() / 1440
        self.box = tk.Toplevel(self.root, bg="#0B1118")
        self.box.overrideredirect(True)
        self.box.attributes("-topmost", True, "-alpha", 0.0)
        self.box.geometry(f"{round(120 * k)}x{round(48 * k)}+{round(24 * k)}+{round(24 * k)}")
        tk.Label(self.box, text="KILL", bg="#0B1118", fg="#FFE14A",
                 font=("Segoe UI", -round(30 * k), "bold")).pack(expand=True)
        self.box.update_idletasks()
        self.hwnd = user32.GetParent(self.box.winfo_id())
        style = user32.GetWindowLongW(self.hwnd, -20)
        # LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE
        user32.SetWindowLongW(self.hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x08000000)
        self.root.after(POLL_MS, self.poll)

    def show_key(self):
        self.label.config(text=f"KILL 버튼: {self.name}\n이 창은 켜둔 채로 게임하세요")

    def choose(self):
        self.choosing = True
        self.held = {vk for vk in range(1, 255) if is_down(vk)}
        self.label.config(text="새로 쓸 키를 누르세요\n(취소: Esc)")
        self.button.config(state="disabled")
        self.root.focus_set()

    def poll(self):
        if self.choosing:
            self.poll_choice()
        else:
            down = is_down(self.key)
            if down and not self.was_down:
                self.mark()
            self.was_down = down
        self.root.after(POLL_MS, self.poll)

    def poll_choice(self):
        pressed = {vk for vk in range(1, 255) if is_down(vk)}
        self.held &= pressed  # 이미 누르고 있던 키는 뗄 때까지 무시
        new = sorted(pressed - self.held - SKIP)
        if not new:
            return
        if new[0] != ESC:
            self.key, self.name = new[0], key_name(new[0])
            save_key(self.key, self.name)
        self.choosing, self.was_down = False, True  # 방금 누른 것은 KILL 로 세지 않는다
        self.button.config(state="normal")
        self.show_key()

    def mark(self):
        with KILL_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.time():.2f}\n")
        self.box.attributes("-alpha", 1.0)
        user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)  # 맨 위로, 포커스는 그대로
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
        self.hide_job = self.root.after(SHOW_MS, self.hide)

    def hide(self):
        self.hide_job = None
        self.box.attributes("-alpha", 0.0)


if __name__ == "__main__":
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    user32.GetParent.restype = ctypes.c_void_p
    user32.GetParent.argtypes = [ctypes.c_void_p]
    user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]
    App().root.mainloop()
