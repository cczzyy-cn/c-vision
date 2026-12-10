"""剪贴板竞态回归测试（平台无关：用假 win32clipboard，不碰真剪贴板）。

回归的 bug：``_paste_clipboard`` 为了输入非 ASCII 文本会临时占用剪贴板，输完再把旧内容写回。
原实现**无条件**恢复，于是如果用户在我们占用期间复制了别的东西，那份**用户新内容会被旧备份覆盖**
——这是本插件里唯一会破坏用户数据的路径。

现在恢复前会比对：只有剪贴板仍是「我们写进去的那份」才恢复。这两个用例分别钉死
「用户改动过 → 绝不覆盖」与「用户没动过 → 正常恢复」。

v0.2.36 又回归了一类**销毁**而非「覆盖」的缺陷：旧实现只备份文本格式，剪贴板里是
图片（CF_DIB）/文件列表（CF_HDROP）时被 EmptyClipboard 清掉就永远回不来了。
:exc:`TestPastePreservesNonTextClipboard` 钉死「非文本内容也要原样恢复」与
「只剩备份不了的句柄格式（CF_BITMAP）时宁可中止也不销毁」。
"""

import sys
import types
import unittest

from cvision import input as input_module


class FakeClipboard:
    """假 win32clipboard：用内存里的 {格式: 数据} 字典模拟剪贴板（支持多格式并存）。

    ``initial`` 三种形态：``str`` → 只有文本；``dict`` → 任意多格式；``None`` → 空剪贴板。
    """

    CF_TEXT = 1
    CF_BITMAP = 2
    CF_OEMTEXT = 7
    CF_DIB = 8
    CF_PALETTE = 9
    CF_UNICODETEXT = 13
    CF_ENHMETAFILE = 14
    CF_HDROP = 15
    CF_LOCALE = 16

    def __init__(self, initial=None, fail_first_open=False):
        if isinstance(initial, dict):
            self._formats = dict(initial)
        elif initial is not None:
            self._formats = {self.CF_UNICODETEXT: initial}
        else:
            self._formats = {}
        self.writes = []
        self.fail_open = False
        #: 只让**第一次** OpenClipboard 失败，模拟「读的时候被占用、随后释放」。
        self.fail_first_open = fail_first_open
        self.open_attempts = 0

    @property
    def text(self):
        return self._formats.get(self.CF_UNICODETEXT)

    @text.setter
    def text(self, value):
        if value is None:
            self._formats.pop(self.CF_UNICODETEXT, None)
        else:
            self._formats[self.CF_UNICODETEXT] = value

    def OpenClipboard(self, *args):
        self.open_attempts += 1
        if self.fail_first_open and self.open_attempts == 1:
            raise OSError("剪贴板被别的进程占用")
        if self.fail_open:
            raise OSError("剪贴板被别的进程占用")

    def CloseClipboard(self):
        pass

    def IsClipboardFormatAvailable(self, fmt):
        return fmt in self._formats

    def EnumClipboardFormats(self, after):
        """返回大于 ``after`` 的下一个格式常量；没有则返回 0（与真 API 同语义）。"""
        for fmt in sorted(self._formats):
            if fmt > after:
                return fmt
        return 0

    def GetClipboardData(self, fmt):
        return self._formats[fmt]

    def EmptyClipboard(self):
        self.writes.append(("empty",))
        self._formats = {}

    def SetClipboardData(self, fmt, value):
        self._formats[fmt] = value
        self.writes.append(("set", value))


class FakeCon:
    CF_TEXT = FakeClipboard.CF_TEXT
    CF_BITMAP = FakeClipboard.CF_BITMAP
    CF_OEMTEXT = FakeClipboard.CF_OEMTEXT
    CF_DIB = FakeClipboard.CF_DIB
    CF_PALETTE = FakeClipboard.CF_PALETTE
    CF_UNICODETEXT = FakeClipboard.CF_UNICODETEXT
    CF_ENHMETAFILE = FakeClipboard.CF_ENHMETAFILE
    CF_HDROP = FakeClipboard.CF_HDROP
    CF_LOCALE = FakeClipboard.CF_LOCALE


class FakePyAutoGUI:
    """假 pyautogui：在「按 Ctrl+V」那一刻模拟用户/系统对剪贴板的改动。"""

    def __init__(self, on_hotkey=None):
        self.on_hotkey = on_hotkey
        self.hotkeys = []

    def hotkey(self, *keys):
        self.hotkeys.append(keys)
        if self.on_hotkey is not None:
            self.on_hotkey()


class PasteTestCase(unittest.TestCase):
    def setUp(self):
        self.original_modules = {
            name: sys.modules.get(name) for name in ("win32clipboard", "win32con")
        }
        self.original_require = input_module._require_pyautogui

    def tearDown(self):
        for name, module in self.original_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        input_module._require_pyautogui = self.original_require

    def _install(self, clipboard, pyautogui):
        fake_clip = types.ModuleType("win32clipboard")
        for attr in ("OpenClipboard", "CloseClipboard", "IsClipboardFormatAvailable",
                     "GetClipboardData", "EmptyClipboard", "SetClipboardData",
                     "EnumClipboardFormats"):
            setattr(fake_clip, attr, getattr(clipboard, attr))
        fake_clip.CF_UNICODETEXT = clipboard.CF_UNICODETEXT
        sys.modules["win32clipboard"] = fake_clip

        fake_con = types.ModuleType("win32con")
        for name in (
            "CF_TEXT", "CF_BITMAP", "CF_OEMTEXT", "CF_DIB", "CF_PALETTE",
            "CF_UNICODETEXT", "CF_ENHMETAFILE", "CF_HDROP", "CF_LOCALE",
        ):
            setattr(fake_con, name, getattr(FakeCon, name))
        sys.modules["win32con"] = fake_con

        input_module._require_pyautogui = lambda: pyautogui


class TestPasteDoesNotClobberUserClipboard(PasteTestCase):
    def test_user_copy_during_paste_is_preserved(self):
        """核心回归：占用期间用户复制了新内容 → 绝不写回旧备份。"""
        clipboard = FakeClipboard(initial="agent 的旧备份")
        # 模拟：Ctrl+V 那一刻（或之后）用户复制了别的东西。
        pyautogui = FakePyAutoGUI(on_hotkey=lambda: setattr(clipboard, "text", "用户刚复制的内容"))
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(clipboard.text, "用户刚复制的内容", "用户的新内容被旧备份覆盖了")
        self.assertNotIn(("set", "agent 的旧备份"), clipboard.writes)

    def test_restores_when_clipboard_untouched(self):
        """用户没动过 → 正常恢复旧内容（保持原有便利性）。"""
        clipboard = FakeClipboard(initial="agent 的旧备份")
        pyautogui = FakePyAutoGUI()  # 不模拟用户改动
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(clipboard.text, "agent 的旧备份")
        self.assertEqual(pyautogui.hotkeys, [("ctrl", "v")])

    def test_no_restore_when_there_was_no_old_text(self):
        """原来剪贴板里没有文本 → 不该伪造一个空文本写回去。"""
        clipboard = FakeClipboard(initial=None)
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(clipboard.text, "中文输入")
        self.assertEqual([w for w in clipboard.writes if w[0] == "set"], [("set", "中文输入")])

    def test_occupied_clipboard_does_not_crash_the_read(self):
        """读剪贴板时被占用（OpenClipboard 抛错）不该让整次输入失败。"""
        clipboard = FakeClipboard(initial="旧备份", fail_first_open=True)
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(pyautogui.hotkeys, [("ctrl", "v")])
        self.assertEqual(clipboard.text, "中文输入", "读不到旧内容时不该有任何恢复动作")


class TestPastePreservesNonTextClipboard(PasteTestCase):
    """v0.2.36 回归：剪贴板里是**非文本**内容时也不许销毁。

    旧实现只备份 CF_UNICODETEXT：图片（CF_DIB）/文件列表（CF_HDROP）被 EmptyClipboard
    清掉后，`old is not None` 的比对永远不成立 → 用户数据静默丢失。
    """

    def test_image_clipboard_is_restored(self):
        """剪贴板里是图片（CF_DIB）→ 粘贴输入后必须原样写回。"""
        dib = b"\x01\x02fake-dib-bytes\x00"
        clipboard = FakeClipboard(initial={FakeClipboard.CF_DIB: dib})
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(pyautogui.hotkeys, [("ctrl", "v")], "粘贴输入本身要正常发生")
        self.assertEqual(clipboard._formats.get(FakeClipboard.CF_DIB), dib, "用户的图片被销毁了")

    def test_file_list_clipboard_is_restored(self):
        """剪贴板里是文件列表（CF_HDROP）→ 同样要原样恢复。"""
        files = ("C:\\报告.docx", "C:\\数据.xlsx")
        clipboard = FakeClipboard(initial={FakeClipboard.CF_HDROP: files})
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(clipboard._formats.get(FakeClipboard.CF_HDROP), files)

    def test_text_and_image_together_both_restored(self):
        """文本与图片并存（部分应用会同时放）→ 两者都要恢复，不许只保一个。"""
        dib = b"fake-dib"
        clipboard = FakeClipboard(
            initial={FakeClipboard.CF_UNICODETEXT: "旧文本", FakeClipboard.CF_DIB: dib}
        )
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertEqual(clipboard.text, "旧文本")
        self.assertEqual(clipboard._formats.get(FakeClipboard.CF_DIB), dib)

    def test_user_copy_during_paste_still_wins_over_image_restore(self):
        """旧竞态语义对图片同样成立：占用期间用户复制了别的东西 → 不做任何恢复。"""
        dib = b"fake-dib"
        clipboard = FakeClipboard(initial={FakeClipboard.CF_DIB: dib})

        def on_hotkey():
            # 真实复制会整体替换剪贴板内容（新文件列表，文本也没了）。
            clipboard._formats.clear()
            clipboard._formats[FakeClipboard.CF_HDROP] = ("C:\\新复制.txt",)

        pyautogui = FakePyAutoGUI(on_hotkey=on_hotkey)
        self._install(clipboard, pyautogui)

        input_module._paste_clipboard("中文输入")

        self.assertNotIn(("set", dib), clipboard.writes, "用户改动过 → 绝不写回旧快照")
        self.assertEqual(clipboard._formats.get(FakeClipboard.CF_HDROP), ("C:\\新复制.txt",), "用户的新内容必须留着")

    def test_bitmap_only_clipboard_aborts_without_destruction(self):
        """只剩 CF_BITMAP（句柄类、备份不了）→ 宁可中止输入，也不许 EmptyClipboard 销毁。"""
        clipboard = FakeClipboard(initial={FakeClipboard.CF_BITMAP: 12345})
        pyautogui = FakePyAutoGUI()
        self._install(clipboard, pyautogui)

        with self.assertRaises(RuntimeError) as ctx:
            input_module._paste_clipboard("中文输入")

        self.assertIn("CF_BITMAP", str(ctx.exception), "错误里要说清是哪类格式、为什么中止")
        self.assertEqual(clipboard.writes, [], "一次写入都不该发生")
        self.assertEqual(pyautogui.hotkeys, [], "更不该真的按下去 Ctrl+V")


if __name__ == "__main__":
    unittest.main()
