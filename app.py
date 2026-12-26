"""Accessible two-pane wxWidgets interface for iPod and iPhone."""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import threading
from pathlib import Path

import wx

import ipod_backend as backend


class DeviceDrop(wx.FileDropTarget):
    def __init__(self, frame: "MainFrame"):
        super().__init__()
        self.frame = frame

    def OnDropFiles(self, x, y, filenames):
        self.frame.add_paths([Path(p) for p in filenames])
        return True


class ComputerDrop(wx.TextDropTarget):
    def __init__(self, frame: "MainFrame"):
        super().__init__()
        self.frame = frame

    def OnDropText(self, x, y, text):
        if not text.startswith("ipodmanager:"):
            return False
        try:
            payload = json.loads(text[len("ipodmanager:"):])
            folder = self.frame.drop_folder(x, y)
            if folder is None:
                self.frame.SetStatusText("Выберите диск или папку назначения.")
                return False
            self.frame.export_selection(payload, folder)
            return True
        except (ValueError, KeyError, TypeError):
            return False


def plural(count, one, few, many):
    """Russian plural form: 1 элемент, 2 элемента, 5 элементов, 21 элемент."""
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def named(control, label, help_text=""):
    control.SetName(label)
    if help_text:
        control.SetHelpText(help_text)
    return control


class TrackErrorDialog(wx.Dialog):
    """Asks what to do after one track failed while copying to the iPod."""

    CHOICES = (("Удалить все с iPod", backend.ON_ERROR_ROLLBACK),
               ("Записать изменения в базу", backend.ON_ERROR_COMMIT),
               ("Игнорировать ошибку", backend.ON_ERROR_SKIP))

    def __init__(self, parent, track_name, error):
        super().__init__(parent, title="Ошибка копирования")
        box = wx.BoxSizer(wx.VERTICAL)
        message = wx.StaticText(self, label=f"Произошла ошибка при копировании трека {track_name}. "
                                            "Выберите дальнейшие действия.")
        message.Wrap(460)
        box.Add(message, 0, wx.ALL, 10)
        details = named(wx.TextCtrl(self, value=str(error), size=(460, 70),
                                    style=wx.TE_MULTILINE | wx.TE_READONLY),
                        "Подробности ошибки")
        box.Add(details, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.buttons = []
        for number, (label, _choice) in enumerate(self.CHOICES):
            button = wx.RadioButton(self, label=label, style=wx.RB_GROUP if number == 0 else 0)
            box.Add(button, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
            self.buttons.append(button)
        self.buttons[-1].SetValue(True)
        box.Add(self.CreateButtonSizer(wx.OK), 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        # Esc and the close button apply the selected action too.
        self.SetEscapeId(wx.ID_OK)
        self.SetSizerAndFit(box)
        self.CentreOnParent()
        self.buttons[-1].SetFocus()

    def choice(self):
        return next(choice for button, (_label, choice) in zip(self.buttons, self.CHOICES)
                    if button.GetValue())


class MainFrame(wx.Frame):
    def __init__(self):
        super().__init__(None, title="iPod Manager", size=(1100, 680))
        self.devices = []
        self.device = None
        self.library = {"tracks": [], "playlists": {}}
        self.ipod_rows = []
        self.pc_rows = []
        self.pc_folder = Path.home()
        self.busy = False
        self.sort_col = 0
        self.sort_reverse = False
        self.pc_sort_col = 0
        self.pc_sort_reverse = False
        self.active_panel = "computer"
        self._syncing_marks = False
        self._mark_sync_pending = {}
        self._mouse_marking = set()
        self._build_ui()
        self.refresh_computer()
        self.rescan()
        self.Centre()

    def _build_ui(self):
        root = wx.Panel(self)
        outer = wx.BoxSizer(wx.VERTICAL)
        split = wx.SplitterWindow(root, style=wx.SP_LIVE_UPDATE)
        self.split = split
        pc_panel = wx.Panel(split)
        ipod_panel = wx.Panel(split)
        self.pc_panel = pc_panel
        self.ipod_panel = ipod_panel
        self._build_computer(pc_panel)
        self._build_device(ipod_panel)
        split.SplitVertically(pc_panel, ipod_panel, 545)
        split.SetMinimumPaneSize(300)
        outer.Add(split, 1, wx.EXPAND | wx.ALL, 4)
        root.SetSizer(outer)
        self.CreateStatusBar()
        self.SetStatusText("Готово.")
        self._build_menu()
        for control, side in ((self.pc_list, "computer"),
                              (self.device_choice, "ipod"), (self.capacity, "ipod"),
                              (self.free_space, "ipod"), (self.skip_verify, "ipod"),
                              (self.category, "ipod"),
                              (self.bitrate, "ipod"), (self.group_by, "ipod"),
                              (self.group_value, "ipod"), (self.ipod_list, "ipod")):
            control.Bind(wx.EVT_SET_FOCUS, lambda event, pane=side: self._on_pane_focus(event, pane))
        self.pc_list.Bind(wx.EVT_KEY_DOWN, self.on_list_key)
        self.ipod_list.Bind(wx.EVT_KEY_DOWN, self.on_list_key)
        self.ipod_list.Bind(wx.EVT_CHAR_HOOK, self.on_ipod_char_hook)
        self._make_markable(self.pc_list)
        self._make_markable(self.ipod_list)

    def _build_menu(self):
        menu = wx.MenuBar()
        copy_id = wx.NewIdRef()
        up_id = wx.NewIdRef()
        browse_id = wx.NewIdRef()
        refresh_id = wx.NewIdRef()
        file_menu = wx.Menu()
        file_menu.Append(browse_id, "Выбрать папку компьютера…\tCtrl+O")
        file_menu.AppendSeparator()
        file_menu.Append(wx.ID_EXIT, "Выход")
        menu.Append(file_menu, "Файл")
        edit_menu = wx.Menu()
        edit_menu.Append(copy_id, "Копировать в другую панель\tF5")
        self.up_menu_item = edit_menu.Append(up_id, "На уровень выше")
        edit_menu.Append(refresh_id, "Обновить панели\tCtrl+R")
        menu.Append(edit_menu, "Правка")
        # As TC's "Выделение" menu. The keys are handled by the lists; the hints
        # are not accelerators so Num+ and Num- still type in text fields.
        mark_menu = wx.Menu()
        for label, handler in (
                ("Отметить группу… (Num +)", lambda _e: self.mark_group(self._active_list(), True)),
                ("Снять отметку с группы… (Num −)", lambda _e: self.mark_group(self._active_list(), False)),
                ("Отметить все (Ctrl+A)", lambda _e: self._mark_range(
                    self._active_list(), 0, self._active_list().GetItemCount() - 1, only=True)),
                ("Снять все отметки (Ctrl+Num −)", lambda _e: self._set_marks(
                    self._active_list(), lambda _index: False)),
                ("Инвертировать отметки (Num *)", lambda _e: self._set_marks(
                    self._active_list(), lambda index: not self._active_list().IsItemChecked(index)))):
            item = mark_menu.Append(wx.ID_ANY, label)
            self.Bind(wx.EVT_MENU, handler, item)
        menu.Append(mark_menu, "Выделение")
        ipod_menu = wx.Menu()
        scan_id = wx.NewIdRef()
        delete_id = wx.NewIdRef()
        backup_id = wx.NewIdRef()
        restore_id = wx.NewIdRef()
        clear_id = wx.NewIdRef()
        ipod_menu.Append(scan_id, "Найти iPod или iPhone\tF2")
        self.ios_check = ipod_menu.Append(wx.ID_ANY, "Проверить синхронизацию iOS…")
        self.ios_check.Enable(False)
        self.Bind(wx.EVT_MENU, self.check_ios_sync, self.ios_check)
        self.ios_sync_pc = ipod_menu.Append(wx.ID_ANY, "Скопировать всю музыку с iOS на компьютер…")
        self.ios_sync_pc.Enable(False)
        self.Bind(wx.EVT_MENU, self.sync_ios_to_pc, self.ios_sync_pc)
        ipod_menu.Append(delete_id, "Удалить выбранное")
        ipod_menu.AppendSeparator()
        backup = ipod_menu.Append(backup_id, "Бэкап…")
        restore = ipod_menu.Append(restore_id, "Восстановить…")
        ipod_menu.AppendSeparator()
        clear = ipod_menu.Append(clear_id, "Очистить медиатеку…")
        self.nano_actions = (backup, restore)
        menu.Append(ipod_menu, "iPod")
        self.SetMenuBar(menu)
        for command, handler in ((wx.ID_EXIT, lambda _e: self.Close()),
                                 (copy_id, self.on_copy),
                                 (up_id, self.on_up),
                                 (browse_id, self.on_browse_pc), (refresh_id, self.on_refresh),
                                 (scan_id, lambda _e: self.rescan()),
                                 (delete_id, self.on_delete_selected),
                                 (backup_id, self.on_backup), (restore_id, self.on_restore),
                                 (clear_id, self.on_clear_library)):
            self.Bind(wx.EVT_MENU, handler, id=command)
        self.SetAcceleratorTable(wx.AcceleratorTable([
            (wx.ACCEL_NORMAL, wx.WXK_F5, copy_id),
            (wx.ACCEL_NORMAL, wx.WXK_F2, scan_id),
            (wx.ACCEL_CTRL, ord("O"), browse_id),
            (wx.ACCEL_CTRL, ord("R"), refresh_id),
        ]))

    def _on_pane_focus(self, event, pane):
        self.active_panel = pane
        event.Skip()

    def on_list_key(self, event):
        """Keyboard in the file lists, modelled on Total Commander."""
        key = event.GetKeyCode()
        source = event.GetEventObject()
        ctrl, shift, alt = event.ControlDown(), event.ShiftDown(), event.AltDown()
        plain = not (ctrl or shift or alt)
        cursor = source.GetFocusedItem()
        last = source.GetItemCount() - 1
        page = max(source.GetCountPerPage() - 1, 1)
        if alt:
            event.Skip()
            return
        if plain and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if source is self.pc_list and cursor >= 0:
                self.open_pc_row(cursor)
            return
        if plain and key == wx.WXK_SPACE:
            self._toggle_mark(source, cursor)
            return
        if plain and key in (wx.WXK_INSERT, wx.WXK_NUMPAD_INSERT):
            self._toggle_mark(source, cursor)
            self._move_cursor(source, cursor + 1)
            return
        if shift and not ctrl and key in (wx.WXK_UP, wx.WXK_DOWN, wx.WXK_NUMPAD_UP, wx.WXK_NUMPAD_DOWN):
            # Each step marks (or unmarks) the row it leaves, as in TC.
            self._toggle_mark(source, cursor)
            self._move_cursor(source, cursor + (-1 if key in (wx.WXK_UP, wx.WXK_NUMPAD_UP) else 1))
            return
        targets = {wx.WXK_HOME: 0, wx.WXK_NUMPAD_HOME: 0, wx.WXK_END: last, wx.WXK_NUMPAD_END: last,
                   wx.WXK_PAGEUP: cursor - page, wx.WXK_NUMPAD_PAGEUP: cursor - page,
                   wx.WXK_PAGEDOWN: cursor + page, wx.WXK_NUMPAD_PAGEDOWN: cursor + page}
        if shift and not ctrl and key in targets:
            target = min(max(targets[key], 0), last)
            self._mark_range(source, min(cursor, target), max(cursor, target))
            self._move_cursor(source, target)
            return
        if ctrl and not shift and key == ord("A"):
            self._mark_range(source, 0, last, only=True)
            return
        if ctrl and not shift and key in (wx.WXK_END, wx.WXK_NUMPAD_END):
            self._mark_range(source, max(cursor, 0), last, only=True)
            self._move_cursor(source, last)
            return
        if key == wx.WXK_NUMPAD_ADD:
            if ctrl:
                self._mark_range(source, 0, last, only=True)
            else:
                self.mark_group(source, True)
            return
        if key == wx.WXK_NUMPAD_SUBTRACT:
            if ctrl:
                self._set_marks(source, lambda _index: False)
            else:
                self.mark_group(source, False)
            return
        if key == wx.WXK_NUMPAD_MULTIPLY:
            self._set_marks(source, lambda index: not source.IsItemChecked(index))
            return
        if key == wx.WXK_BACK and source is self.pc_list:
            self.on_up(None)
            return
        if key in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and source is self.ipod_list:
            self.on_delete_selected(None)
            return
        # Everything else is handled by the list itself. Plain navigation only
        # moves the cursor; Ctrl (Ctrl+Space) turns the resulting selection into marks.
        self._after_native(event, keep_marks=not ctrl)

    def on_ipod_char_hook(self, event):
        if event.GetKeyCode() in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
            self.on_delete_selected(None)
            return
        event.Skip()

    # Checkboxes are the user's marks, announced by screen readers as "отмечено".
    # The selection always mirrors them, while the cursor (focused row) moves
    # with the arrows and type-ahead without marking anything. Windows selects
    # the cursor row on its own (on focus, on arrows); that is undone here.
    def _make_markable(self, control):
        control.EnableCheckBoxes(True)
        control.Bind(wx.EVT_LIST_ITEM_CHECKED, lambda e: self._on_mark_toggled(e, True))
        control.Bind(wx.EVT_LIST_ITEM_UNCHECKED, lambda e: self._on_mark_toggled(e, False))
        control.Bind(wx.EVT_SET_FOCUS, lambda e: self._after_native(e, keep_marks=True))
        control.Bind(wx.EVT_CHAR, lambda e: self._after_native(e, keep_marks=True))
        # A click, Ctrl+click or Shift+click marks what it selects. The list
        # changes the selection only once it knows the click is not a drag, so
        # the selection events after a mouse press are what count.
        control.Bind(wx.EVT_LEFT_DOWN, self._on_list_mouse_down)
        control.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_list_selection)
        control.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._on_list_selection)

    def _on_list_mouse_down(self, event):
        self._mouse_marking.add(id(event.GetEventObject()))
        self._after_native(event, keep_marks=False)

    def _on_list_selection(self, event):
        control = event.GetEventObject()
        if not self._syncing_marks and id(control) in self._mouse_marking:
            self._after_native(event, keep_marks=False)
        else:
            event.Skip()

    def _on_mark_toggled(self, event, checked):
        """A checkbox clicked with the mouse marks or unmarks its row."""
        control, index = event.GetEventObject(), event.GetIndex()
        if not self._syncing_marks and 0 <= index < control.GetItemCount():
            if index < self._first_selectable(control):
                self._set_marks(control, control.IsItemChecked)  # ".." is never marked
            else:
                control.Select(index, checked)
        event.Skip()

    def _after_native(self, event, keep_marks):
        """Once the list has handled the event itself, reconcile marks and selection."""
        control = event.GetEventObject()
        key = id(control)
        if keep_marks:
            self._mouse_marking.discard(key)  # keyboard again: the cursor moves alone
        if key not in self._mark_sync_pending:
            wx.CallAfter(self._reconcile_marks, control)
        self._mark_sync_pending[key] = self._mark_sync_pending.get(key, True) and keep_marks
        event.Skip()

    def _reconcile_marks(self, control):
        keep_marks = self._mark_sync_pending.pop(id(control), True)
        if control:
            self._set_marks(control, control.IsItemChecked if keep_marks else control.IsSelected)

    def _set_marks(self, control, should_mark):
        """Mark the rows for which should_mark(index) is true; selection follows."""
        first = self._first_selectable(control)
        marks = [index >= first and bool(should_mark(index))
                 for index in range(control.GetItemCount())]
        self._syncing_marks = True
        try:
            for index, marked in enumerate(marks):
                if control.IsItemChecked(index) != marked:
                    control.CheckItem(index, marked)
                if control.IsSelected(index) != marked:
                    control.Select(index, marked)
        finally:
            self._syncing_marks = False
        self._update_count(control)
        return sum(marks)

    def _first_selectable(self, control):
        return 1 if control is self.pc_list and self.pc_rows and self.pc_rows[0] is None else 0

    def _update_count(self, control):
        """Show "N элементов, отмечено K" under the list, as TC does."""
        total = control.GetItemCount() - self._first_selectable(control)
        marked = sum(control.IsItemChecked(index) for index in range(control.GetItemCount()))
        label = (self.pc_count if control is self.pc_list else self.ipod_count)
        label.SetLabel(f"{total} {plural(total, 'элемент', 'элемента', 'элементов')}"
                       + (f", отмечено {marked}" if marked else ""))

    def _toggle_mark(self, control, index):
        if index >= self._first_selectable(control):
            mark = not control.IsItemChecked(index)
            self._set_marks(control, lambda i: mark if i == index else control.IsItemChecked(i))

    def _mark_range(self, control, start, end, only=False):
        """Mark rows start..end; with only, everything else is unmarked."""
        self._set_marks(control, lambda i: start <= i <= end or (not only and control.IsItemChecked(i)))

    @staticmethod
    def _move_cursor(control, index):
        if 0 <= index < control.GetItemCount():
            control.Focus(index)

    def _list_text(self, control, index):
        """The name a group mask is matched against: file name or song title."""
        return control.GetItemText(index, 0 if control is self.pc_list else 1)

    def mark_group(self, control, mark):
        title = "Отметить группу" if mark else "Снять отметку с группы"
        with wx.TextEntryDialog(self, "Маска, например *.mp3. Несколько масок разделяйте точкой с запятой.",
                                title, "*.*") as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            masks = [m.strip().casefold() for m in dialog.GetValue().split(";") if m.strip()]
        # As in TC, *.* means every name, with or without an extension.
        masks = ["*" if m == "*.*" else m for m in masks]

        def matches(index):
            name = self._list_text(control, index).casefold()
            return any(fnmatch.fnmatchcase(name, m) for m in masks)

        self._set_marks(control, lambda i: mark if matches(i) else control.IsItemChecked(i))
        control.SetFocus()

    def _active_list(self):
        return self.pc_list if self.active_panel == "computer" else self.ipod_list

    def on_copy(self, _event):
        if self.active_panel == "ipod":
            self.on_export(None)
        else:
            self.on_add(None)

    def on_up(self, _event):
        if self.active_panel == "computer":
            if self.pc_folder is None:
                return
            parent = self.pc_folder.parent
            self.navigate_pc(None if parent == self.pc_folder else parent)
        else:
            self.SetStatusText("В панели iPod выберите категорию или группировку.")

    def on_refresh(self, _event):
        self.refresh_computer()
        self.load_device()

    def _build_computer(self, panel):
        box = wx.BoxSizer(wx.VERTICAL)
        # The heading names the open folder; it also labels the list for screen readers.
        self.pc_heading = wx.StaticText(panel, label="Компьютер",
                                        style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE)
        self.pc_heading.SetFont(self.pc_heading.GetFont().Bold())
        box.Add(self.pc_heading, 0, wx.EXPAND | wx.ALL, 5)
        self.pc_list = named(wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES),
                             "Файлы компьютера", "Выберите файлы; Enter открывает папку; F5 копирует в другую панель")
        for label, width in (("Имя", 270), ("Тип", 85), ("Размер", 90)):
            self.pc_list.InsertColumn(self.pc_list.GetColumnCount(), label, width=width)
        self.pc_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.on_pc_activate)
        self.pc_list.Bind(wx.EVT_LIST_COL_CLICK, self.on_pc_sort_column)
        self.pc_list.Bind(wx.EVT_LIST_BEGIN_DRAG, self.on_pc_drag)
        self.pc_list.SetDropTarget(ComputerDrop(self))
        box.Add(self.pc_list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 5)
        self.pc_count = wx.StaticText(panel, label="0 элементов")
        box.Add(self.pc_count, 0, wx.ALL, 5)
        panel.SetSizer(box)

    def _build_device(self, panel):
        box = wx.BoxSizer(wx.VERTICAL)
        self.ipod_heading = wx.StaticText(panel, label="iPod")
        self.ipod_heading.SetFont(self.ipod_heading.GetFont().Bold())
        box.Add(self.ipod_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 5)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Устройство:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.device_choice = named(wx.Choice(panel), "Найденные iPod и iPhone")
        self.device_choice.Bind(wx.EVT_CHOICE, self.on_device_choice)
        row.Add(self.device_choice, 1, wx.RIGHT, 5)
        box.Add(row, 0, wx.EXPAND | wx.ALL, 5)

        # Read-only fields rather than static text so Tab reaches them.
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Ёмкость:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.capacity = named(wx.TextCtrl(panel, value="—", style=wx.TE_READONLY), "Ёмкость")
        row.Add(self.capacity, 1, wx.RIGHT, 8)
        row.Add(wx.StaticText(panel, label="Свободно:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.free_space = named(wx.TextCtrl(panel, value="—", style=wx.TE_READONLY), "Свободно")
        row.Add(self.free_space, 1, wx.RIGHT, 5)
        box.Add(row, 0, wx.EXPAND | wx.ALL, 5)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Категория:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.category = named(wx.Choice(panel, choices=list(backend.CATEGORIES)), "Категория iPod")
        self.category.SetSelection(0)
        self.category.Bind(wx.EVT_CHOICE, self.on_category)
        row.Add(self.category, 1, wx.RIGHT, 8)
        self.bitrate_label = wx.StaticText(panel, label="Снижать песни до:")
        row.Add(self.bitrate_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.bitrate = named(wx.Choice(panel, choices=["Не снижать", "128 кбит/с", "192 кбит/с", "256 кбит/с"]),
                             "Битрейт при копировании песен")
        self.bitrate.SetSelection(0)
        row.Add(self.bitrate, 0)
        box.Add(row, 0, wx.EXPAND | wx.ALL, 5)
        self.skip_verify = named(wx.CheckBox(panel, label="Пропускать проверку песен после копирования на iPod"),
                                 "Пропускать проверку песен после копирования на iPod",
                                 "Не перечитывать скопированные файлы с iPod для сверки")
        box.Add(self.skip_verify, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Группировка:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        self.group_by = named(wx.Choice(panel, choices=["Все", "Исполнители", "Альбомы", "Плейлисты"]),
                              "Группировка записей iPod")
        self.group_by.SetSelection(0)
        self.group_by.Bind(wx.EVT_CHOICE, self.on_group)
        row.Add(self.group_by, 0, wx.RIGHT, 6)
        self.group_value = named(wx.Choice(panel), "Значение группировки")
        self.group_value.Bind(wx.EVT_CHOICE, lambda _e: self.refresh_ipod_list())
        row.Add(self.group_value, 1)
        box.Add(row, 0, wx.EXPAND | wx.ALL, 5)

        self.ipod_list = named(wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_HRULES | wx.LC_VRULES),
                               "Содержимое iPod", "Выберите записи; F5 копирует, Delete удаляет")
        for label, width in (("Исполнитель", 105), ("Название", 150), ("Альбом", 105),
                             ("Формат", 55), ("Битрейт", 65)):
            self.ipod_list.InsertColumn(self.ipod_list.GetColumnCount(), label, width=width)
        self.ipod_list.Bind(wx.EVT_LIST_COL_CLICK, self.on_sort_column)
        self.ipod_list.Bind(wx.EVT_LIST_BEGIN_DRAG, self.on_ipod_drag)
        self.ipod_list.SetDropTarget(DeviceDrop(self))
        box.Add(self.ipod_list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 5)
        self.ipod_count = wx.StaticText(panel, label="0 элементов")
        box.Add(self.ipod_count, 0, wx.ALL, 5)
        panel.SetSizer(box)

    def _work(self, message, job, done=None):
        if self.busy:
            self.SetStatusText("Дождитесь завершения текущей операции.")
            return
        self.busy = True
        self.device_choice.Disable()
        self.SetStatusText(message)

        def run():
            try:
                result = job(lambda value: wx.CallAfter(self.SetStatusText, value))
            except Exception as exc:
                if isinstance(exc, backend.CacheCleanupError) and exc.uploaded:
                    wx.CallAfter(self._finish_cache_warning, exc, done)
                else:
                    wx.CallAfter(self._finish_error, str(exc))
            else:
                wx.CallAfter(self._finish_success, result, done)

        threading.Thread(target=run, daemon=True).start()

    def _finish_error(self, message):
        self.busy = False
        self.device_choice.Enable()
        self.refresh_space()
        self.SetStatusText("Ошибка: " + message)
        wx.MessageBox(message, "Ошибка", wx.OK | wx.ICON_ERROR, self)

    def _finish_cache_warning(self, error, done):
        self.busy = False
        self.device_choice.Enable()
        if done:
            done(error.uploaded)
        self.refresh_space()
        wx.MessageBox(
            f"На iPod записано {error.uploaded} файлов. {error}\n"
            "Медиатека будет обновлена в панели iPod; оставшуюся папку кэша можно удалить позже.",
            "Медиатека записана, кэш остался", wx.OK | wx.ICON_WARNING, self)

    def _finish_success(self, result, done):
        self.busy = False
        self.device_choice.Enable()
        if done:
            done(result)
        self.refresh_space()

    def refresh_space(self):
        """Show the selected iPod's capacity and free space."""
        def size(value):
            return f"{value / 1024 ** 3:.1f} ГБ".replace(".", ",")

        if self.device and self.device.ios_udid:
            space = self.device.ios_space
            self.capacity.SetValue(size(space[0]) if space else "—")
            self.free_space.SetValue(size(space[1]) if space else "—")
            return
        try:
            usage = shutil.disk_usage(self.device.path) if self.device else None
        except OSError:
            usage = None
        self.capacity.SetValue(size(usage.total) if usage else "—")
        self.free_space.SetValue(size(usage.free) if usage else "—")

    def rescan(self):
        def done(devices):
            selected_path = self.device.path if self.device else None
            selected_generation = self.device.generation if self.device else None
            self.devices = devices
            self.device_choice.Clear()
            for device in devices:
                label = device.ipod_name or device.display_name
                if device.ios_udid:
                    transport = "Apple Mobile Device" if device.ios_mux_port == backend.ios_usb.APPLE_PORT else "WSL"
                    label = f"{label} — {device.display_name}, iOS {device.ios_version} ({transport})"
                else:
                    label = f"{label} — {device.path}"
                self.device_choice.Append(label)
            if devices:
                selected = next((i for i, d in enumerate(devices) if d.path == selected_path), 0)
                self.device_choice.SetSelection(selected)
                if devices[selected].generation == "(6th/7th gen)" and selected_path == devices[selected].path:
                    devices[selected].generation = selected_generation
                self.choose_device(selected)
            else:
                self.device = None
                self.library = {"tracks": [], "playlists": {}}
                self._device_controls()
                self.refresh_ipod_list()
                self.SetStatusText("Устройства не найдены. Подключите USB и нажмите F2. "
                                   "Для iOS без Apple Mobile Device запустите connect-ios.cmd.")

        self._work("Поиск iPod и iPhone…", lambda _progress: backend.scan_devices(), done)

    def on_device_choice(self, _event):
        index = self.device_choice.GetSelection()
        if 0 <= index < len(self.devices):
            self.choose_device(index)

    def choose_device(self, index):
        device = self.devices[index]
        if device.generation == "(6th/7th gen)":
            with wx.SingleChoiceDialog(self, "Не удалось определить поколение iPod nano. Выберите модель плеера:",
                                       "Поколение iPod nano", ["6th Gen", "7th Gen"]) as dialog:
                if dialog.ShowModal() != wx.ID_OK:
                    self.device = None
                    self.library = {"tracks": [], "playlists": {}}
                    self._device_controls()
                    self.refresh_ipod_list()
                    self.refresh_space()
                    return
                device.generation = dialog.GetStringSelection()
        self.device = device
        self.library = {"tracks": [], "playlists": {}}
        self._device_controls()
        if device.ios_udid and self.category.GetStringSelection() != "Файлы":
            self.category.SetStringSelection("Музыка")
        self.refresh_group_values()
        self.load_device()

    def _device_controls(self):
        ios = bool(self.device and self.device.ios_udid)
        self.ios_check.Enable(ios)
        self.ios_sync_pc.Enable(ios)
        self.ipod_heading.SetLabel(self.device.display_name if ios else "iPod")
        for action in self.nano_actions:
            action.Enable(not ios)
        self.bitrate.Enable()
        self.bitrate_label.Enable()
        self.skip_verify.SetLabel("Пропускать проверку файлов после копирования" if ios else
                                  "Пропускать проверку песен после копирования на iPod")
        self.skip_verify.SetName(self.skip_verify.GetLabel())
        self.ipod_heading.GetParent().Layout()

    def sync_ios_to_pc(self, _event):
        device = self.device
        if self.busy or not device or not device.ios_udid:
            return
        with wx.DirDialog(self, "Выберите папку для музыки с iPod или iPhone",
                          defaultPath=str(self.pc_folder or Path.home())) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            folder = Path(dialog.GetPath())

        def job(progress):
            library = backend.load_library(device)
            tracks = [t for t in library["tracks"] if backend.track_category(t) == "Музыка"]
            copied = backend.export_tracks(device, tracks, folder, progress)
            return library, len(copied), len(tracks) - len(copied)

        def done(result):
            self.library, copied, existing = result
            self.refresh_group_values()
            if self.pc_folder == folder:
                self.refresh_computer()
            self.SetStatusText(f"Скопировано треков: {copied}. Уже были в папке: {existing}.")

        self._work("Чтение музыки с iOS…", job, done)

    def check_ios_sync(self, _event):
        device = self.device
        if not device or not device.ios_udid:
            return

        def job(_progress):
            info = backend.ios_usb.sync_status(device)
            info["library_tracks"] = len(backend.load_library(device)["tracks"])
            return info

        def done(info):
            permission = "разрешена" if info["manual"] else "запрещена"
            message = f"Устройство на связи. Ручная синхронизация {permission}.\n"
            message += f"В актуальной медиатеке {info['library_tracks']} треков.\n"
            message += "Для добавления аудио выберите раздел «Музыка» и нажмите F5."
            self.SetStatusText(f"{device.display_name}. Ручная синхронизация {permission}.")
            wx.MessageBox(message, "Синхронизация iOS", wx.OK | wx.ICON_INFORMATION, self)

        self._work("Проверка канала синхронизации…", job, done)

    def load_device(self):
        if not self.device:
            return
        device = self.device

        def done(library):
            if device is not self.device:
                return
            self.library = library
            self.refresh_group_values()
            count = len(library["tracks"])
            status = f"{device.display_name}: {count} {plural(count, 'запись', 'записи', 'записей')}."
            if device.ios_udid:
                status += " F5 — перенос музыки в обе стороны."
            self.SetStatusText(status)

        self._work("Чтение базы iPod…", lambda _progress: backend.load_library(device), done)

    def on_category(self, _event):
        self.refresh_group_values()

    def on_group(self, _event):
        self.refresh_group_values()

    def refresh_group_values(self):
        category = self.category.GetStringSelection()
        files = bool(self.device and self.device.ios_udid and category == "Файлы")
        self.group_by.Enable(not files)
        self.group_value.Enable(not files)
        if files:
            self.group_by.SetSelection(0)
        group = self.group_by.GetStringSelection()
        tracks = [t for t in self.library["tracks"] if backend.track_category(t) == category]
        if group == "Исполнители":
            values = sorted({t.get("Artist") or "Неизвестный исполнитель" for t in tracks}, key=str.casefold)
        elif group == "Альбомы":
            values = sorted({t.get("Album") or "Без альбома" for t in tracks}, key=str.casefold)
        elif group == "Плейлисты" and category != "Файлы":
            values = sorted(self.library["playlists"], key=str.casefold)
        else:
            values = []
        previous = self.group_value.GetStringSelection()
        self.group_value.SetItems(["Все"] + values)
        self.group_value.SetStringSelection(previous if previous in values else "Все")
        self.refresh_ipod_list()

    def refresh_ipod_list(self):
        category = self.category.GetStringSelection()
        group = self.group_by.GetStringSelection()
        value = self.group_value.GetStringSelection()
        self.ipod_rows = []
        if category == "Файлы":
            if self.device and self.device.ios_udid:
                self.ipod_rows = [{"raw_path": path, "Title": path.rsplit("/", 1)[-1]}
                                  for path in self.library.get("files", [])]
            elif self.device:
                root = Path(self.device.path) / "Files"
                if root.is_dir():
                    self.ipod_rows = [{"raw_path": p, "Title": p.name} for p in root.rglob("*") if p.is_file()]
        else:
            for track in self.library["tracks"]:
                if backend.track_category(track) != category:
                    continue
                if value and value != "Все":
                    if group == "Исполнители" and (track.get("Artist") or "Неизвестный исполнитель") != value:
                        continue
                    if group == "Альбомы" and (track.get("Album") or "Без альбома") != value:
                        continue
                    if group == "Плейлисты" and track.get("dbid") not in self.library["playlists"].get(value, set()):
                        continue
                self.ipod_rows.append(track)
        columns = (lambda t: (str(t.get("Artist") or ""), str(t.get("Title") or ""),
                              str(t.get("Album") or ""), str(t.get("filetype") or ""),
                              str(t.get("bitrate") or "")))
        def sort_key(track):
            if self.sort_col == 4:  # bitrate is numeric
                return (int(track.get("bitrate") or 0), "")
            return (0, columns(track)[self.sort_col].casefold())
        self.ipod_rows.sort(key=sort_key, reverse=self.sort_reverse)
        old_cursor = self.ipod_list.GetFocusedItem()
        self.ipod_list.Freeze()
        self.ipod_list.DeleteAllItems()
        for track in self.ipod_rows:
            values = columns(track)
            index = self.ipod_list.InsertItem(self.ipod_list.GetItemCount(), values[0])
            for col, text in enumerate(values[1:], 1):
                self.ipod_list.SetItem(index, col, text)
        self.ipod_list.Thaw()
        if self.ipod_rows:
            self.ipod_list.Focus(min(max(old_cursor, 0), len(self.ipod_rows) - 1))
        self._update_count(self.ipod_list)

    def on_sort_column(self, event):
        col = event.GetColumn()
        self.sort_reverse = not self.sort_reverse if self.sort_col == col else False
        self.sort_col = col
        self.refresh_ipod_list()

    def navigate_pc(self, folder):
        # As in TC, going up puts the cursor on the folder (or drive) just left.
        previous = self.pc_folder
        if folder is None:
            self.pc_folder = None
            self.refresh_computer(cursor_on=Path(previous.anchor) if previous else None)
            return
        folder = Path(folder).expanduser().resolve()
        if not folder.is_dir():
            wx.MessageBox("Папка не существует.", "Путь", wx.OK | wx.ICON_WARNING, self)
            return
        self.pc_folder = folder
        self.refresh_computer(cursor_on=previous)

    def refresh_computer(self, cursor_on=None):
        """Re-read the folder; the cursor goes to cursor_on, else stays on its file, else the top."""
        old_cursor = self.pc_list.GetFocusedItem()
        if cursor_on is None and 0 <= old_cursor < len(self.pc_rows):
            cursor_on = self.pc_rows[old_cursor]
        at_drives = self.pc_folder is None
        self.pc_heading.SetLabel("Компьютер — " + ("Этот компьютер" if at_drives else str(self.pc_folder)))
        self.up_menu_item.Enable(not at_drives)
        if at_drives:
            self.pc_rows = [Path(drive) for drive in os.listdrives()]
        else:
            try:
                paths = list(self.pc_folder.iterdir())
                def sort_key(path):
                    if self.pc_sort_col == 1:
                        return (path.suffix.casefold(), path.name.casefold())
                    if self.pc_sort_col == 2:
                        try:
                            size = path.stat().st_size if path.is_file() else -1
                        except OSError:
                            size = -1
                        return (size, path.name.casefold())
                    return (path.is_file(), path.name.casefold())
                self.pc_rows = [None] + sorted(paths, key=sort_key, reverse=self.pc_sort_reverse)
            except OSError as exc:
                self.pc_rows = [None]
                self.SetStatusText(str(exc))
        self.pc_list.Freeze()
        self.pc_list.DeleteAllItems()
        for path in self.pc_rows:
            if path is None:
                index = self.pc_list.InsertItem(self.pc_list.GetItemCount(), "..")
                self.pc_list.SetItem(index, 1, "На уровень выше")
                continue
            if at_drives:
                index = self.pc_list.InsertItem(self.pc_list.GetItemCount(), str(path))
                self.pc_list.SetItem(index, 1, "Диск")
                continue
            try:
                size = str(path.stat().st_size) if path.is_file() else ""
            except OSError:
                size = ""
            index = self.pc_list.InsertItem(self.pc_list.GetItemCount(), path.name)
            self.pc_list.SetItem(index, 1, "Папка" if path.is_dir() else path.suffix.lower())
            self.pc_list.SetItem(index, 2, size)
        self.pc_list.Thaw()
        if self.pc_rows:
            cursor = next((index for index, path in enumerate(self.pc_rows)
                           if path is not None and path == cursor_on), 0)
            self.pc_list.Focus(cursor)
        self._update_count(self.pc_list)

    def on_pc_sort_column(self, event):
        col = event.GetColumn()
        self.pc_sort_reverse = not self.pc_sort_reverse if col == self.pc_sort_col else False
        self.pc_sort_col = col
        self.refresh_computer()

    def on_browse_pc(self, _event):
        with wx.DirDialog(self, "Выберите папку компьютера", defaultPath=str(self.pc_folder or Path.home())) as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.navigate_pc(dialog.GetPath())

    def on_pc_activate(self, event):
        self.open_pc_row(event.GetIndex())

    def open_pc_row(self, index):
        """Enter or double click: open a folder or drive, ".." goes up."""
        path = self.pc_rows[index]
        if path is None:
            self.on_up(None)
        elif path.is_dir():
            self.navigate_pc(path)

    @staticmethod
    def _selected_indices(control):
        """Marked rows, or the row under the cursor when nothing is marked."""
        indices = [index for index in range(control.GetItemCount()) if control.IsItemChecked(index)]
        if not indices and control.GetFocusedItem() >= 0:
            indices = [control.GetFocusedItem()]
        return indices

    def selected_pc(self):
        if self.pc_folder is None:
            return []
        return [self.pc_rows[i] for i in self._selected_indices(self.pc_list) if self.pc_rows[i] is not None]

    def selected_ipod(self):
        return [self.ipod_rows[i] for i in self._selected_indices(self.ipod_list)]

    def on_pc_drag(self, _event):
        self._set_marks(self.pc_list, self.pc_list.IsSelected)  # dragging is a mouse selection
        paths = self.selected_pc()
        if not paths:
            return
        data = wx.FileDataObject()
        for path in paths:
            data.AddFile(str(path))
        source = wx.DropSource(self.pc_list)
        source.SetData(data)
        source.DoDragDrop(wx.Drag_CopyOnly)

    def on_ipod_drag(self, _event):
        self._set_marks(self.ipod_list, self.ipod_list.IsSelected)  # dragging is a mouse selection
        tracks = self.selected_ipod()
        if not tracks:
            return
        payload = {"device": self.device.path, "ids": [t.get("dbid") for t in tracks],
                   "files": [str(t["raw_path"]) for t in tracks if "raw_path" in t]}
        source = wx.DropSource(self.ipod_list)
        source.SetData(wx.TextDataObject("ipodmanager:" + json.dumps(payload)))
        source.DoDragDrop(wx.Drag_CopyOnly)

    def drop_folder(self, x, y):
        index, _flags = self.pc_list.HitTest((x, y))
        if 0 <= index < len(self.pc_rows) and self.pc_rows[index] is not None and self.pc_rows[index].is_dir():
            return self.pc_rows[index]
        return self.pc_folder

    def _selected_bitrate(self):
        return (None, 128, 192, 256)[self.bitrate.GetSelection()]

    def on_add(self, _event):
        self.add_paths(self.selected_pc())

    def add_paths(self, paths):
        if not self.device:
            wx.MessageBox("Сначала выберите iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        if not paths:
            wx.MessageBox("Выберите файлы или папки на компьютере.", "Компьютер", wx.OK | wx.ICON_INFORMATION, self)
            return
        device, category, bitrate = self.device, self.category.GetStringSelection(), self._selected_bitrate()
        if device.ios_udid and category not in ("Музыка", "Файлы"):
            wx.MessageBox("На iOS загрузка доступна в разделах «Музыка» и «Файлы».",
                          "Медиатека iOS", wx.OK | wx.ICON_INFORMATION, self)
            return
        verify_copies = not self.skip_verify.GetValue()

        def show_committed_library(library):
            refreshed = threading.Event()
            errors = []

            def apply():
                try:
                    if device is not self.device:
                        raise RuntimeError("Выбранный iPod изменился во время копирования.")
                    self.library = library
                    self.category.SetStringSelection(category)
                    self.group_by.SetSelection(0)
                    self.refresh_group_values()
                    self.SetStatusText("Список iPod обновлён. Проверка скопированных файлов…")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    refreshed.set()

            wx.CallAfter(apply)
            if not refreshed.wait(60):
                raise RuntimeError("Не удалось обновить список iPod в окне за 60 секунд.")
            if errors:
                raise errors[0]

        failed = []
        stopped = []
        skip_out_of_space = []

        def ask_on_error(path, error):
            """Worker thread: wait for the user's choice in the main thread."""
            out_of_space = type(error).__name__ == "_OutOfSpaceError"
            if out_of_space and skip_out_of_space:
                # Every further track would hit the same full disk; asked once is enough.
                failed.append(path.name)
                return backend.ON_ERROR_SKIP
            answered = threading.Event()
            answer = [backend.ON_ERROR_ROLLBACK]

            def ask():
                try:
                    with TrackErrorDialog(self, path.name, error) as dialog:
                        dialog.ShowModal()
                        answer[0] = dialog.choice()
                finally:
                    answered.set()

            wx.CallAfter(ask)
            answered.wait()
            if answer[0] != backend.ON_ERROR_ROLLBACK:
                failed.append(path.name)
            if answer[0] == backend.ON_ERROR_COMMIT:
                stopped.append(True)
            if out_of_space and answer[0] == backend.ON_ERROR_SKIP:
                skip_out_of_space.append(True)
            return answer[0]

        def done(count):
            text = f"Добавлено на iPod: {count} {plural(count, 'файл', 'файла', 'файлов')}."
            if failed:
                text += f" Не скопировано из-за ошибок: {', '.join(failed)}."
            if stopped:
                text += " Копирование остановлено по вашему выбору."
            self.SetStatusText(text)
            if device.ios_udid and category == "Файлы":
                self.load_device()
            elif category == "Файлы":
                self.refresh_ipod_list()

        self._work("Копирование на iPod…",
                   lambda progress: backend.add_files(
                       device, paths, category, bitrate, progress,
                       on_library_committed=show_committed_library,
                       verify_copies=verify_copies, on_track_error=ask_on_error), done)

    def on_export(self, _event):
        if self.pc_folder is None:
            wx.MessageBox("Сначала откройте диск или папку назначения в панели компьютера.",
                          "Компьютер", wx.OK | wx.ICON_INFORMATION, self)
            return
        tracks = self.selected_ipod()
        if not tracks:
            wx.MessageBox("Выберите записи на iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.export_selection({"device": self.device.path,
                               "ids": [t.get("dbid") for t in tracks],
                               "files": [str(t["raw_path"]) for t in tracks if "raw_path" in t]},
                              self.pc_folder)

    def export_selection(self, payload, folder):
        if folder is None:
            wx.MessageBox("Сначала откройте диск или папку назначения в панели компьютера.",
                          "Компьютер", wx.OK | wx.ICON_INFORMATION, self)
            return
        if not self.device or payload.get("device") != self.device.path:
            wx.MessageBox("Выберите тот же iPod, с которого начато копирование.", "iPod",
                          wx.OK | wx.ICON_WARNING, self)
            return
        ids = set(payload.get("ids", [])) - {None}
        tracks = [t for t in self.library["tracks"] if t.get("dbid") in ids]
        raw = []
        if self.device.ios_udid:
            paths = set(payload.get("files", []))
            tracks.extend({"raw_path": path} for path in self.library.get("files", []) if path in paths)
        else:
            root = Path(self.device.path).resolve()
            raw = [Path(p).resolve() for p in payload.get("files", [])]
            if any(not p.is_relative_to(root / "Files") for p in raw):
                wx.MessageBox("Недопустимый путь файла iPod.", "Ошибка", wx.OK | wx.ICON_ERROR, self)
                return
        folder = Path(folder)
        device = self.device

        def job(progress):
            exported = backend.export_tracks(device, tracks, folder, progress)
            for path in raw:
                target = backend._unique_path(folder, path.name)
                progress(f"Копирование: {path.name}")
                shutil.copy2(path, target)
                exported.append(target)
            return len(exported)

        def done(count):
            status = f"Скопировано с iPod: {count} {plural(count, 'файл', 'файла', 'файлов')}."
            if device.ios_udid and count < len(tracks):
                status += f" Уже были в папке: {len(tracks) - count}."
            self.SetStatusText(status)
            self.refresh_computer()

        self._work("Экспорт с iPod…", job, done)

    def on_backup(self, _event):
        if not self.device:
            wx.MessageBox("Сначала выберите iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        with wx.DirDialog(self, "Выберите папку для бэкапа", defaultPath=str(self.pc_folder or Path.home())) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            folder = Path(dialog.GetPath())
        device = self.device
        self._work("Создание бэкапа…", lambda progress: backend.create_backup(device, folder, progress),
                   lambda path: (self.SetStatusText(f"Бэкап готов: {path}"),
                                 wx.MessageBox(f"Бэкап сохранён в:\n{path}", "Бэкап", wx.OK | wx.ICON_INFORMATION, self)))

    def on_delete_selected(self, _event):
        if self.active_panel != "ipod":
            self.SetStatusText("Delete удаляет записи только из активной панели iPod.")
            return
        if self.busy:
            self.SetStatusText("Дождитесь завершения текущей операции.")
            return
        if not self.device:
            wx.MessageBox("Сначала выберите iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        selected = self.selected_ipod()
        if not selected:
            wx.MessageBox("Выберите записи в панели iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        count = len(selected)
        if wx.MessageBox(f"Удалить выбранные записи с iPod ({count} шт.)? Действие необратимо.",
                         "Удаление с iPod", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                         self) != wx.YES:
            return
        device = self.device
        ids = [track.get("dbid") for track in selected if "raw_path" not in track]
        raw = [track["raw_path"] for track in selected if "raw_path" in track]

        def done(deleted):
            self.SetStatusText(f"Удалено с iPod: {deleted} {plural(deleted, 'запись', 'записи', 'записей')}.")
            self.load_device()

        self._work("Удаление с iPod…",
                   lambda progress: backend.delete_items(device, ids, raw, progress=progress), done)

    def on_clear_library(self, _event):
        if self.busy:
            self.SetStatusText("Дождитесь завершения текущей операции.")
            return
        if not self.device:
            wx.MessageBox("Сначала выберите iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        warning = ("ВНИМАНИЕ: это сотрёт все данные медиатеки выбранного iPod: "
                   "музыку, видео, подкасты, аудиокниги, плейлисты и файлы из раздела «Файлы». "
                   "Действие необратимо. Продолжить?")
        if wx.MessageBox(warning, "Очистить медиатеку",
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) != wx.YES:
            return
        device = self.device

        def done(deleted):
            self.SetStatusText(f"Медиатека очищена. Удалено записей и файлов: {deleted}.")
            self.load_device()

        self._work("Очистка медиатеки…",
                   lambda progress: backend.delete_items(device, clear=True, progress=progress), done)

    def on_restore(self, _event):
        if not self.device:
            wx.MessageBox("Сначала выберите iPod.", "iPod", wx.OK | wx.ICON_INFORMATION, self)
            return
        with wx.DirDialog(self, "Выберите папку бэкапа с manifest.json", defaultPath=str(self.pc_folder or Path.home())) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            folder = Path(dialog.GetPath())
        if wx.MessageBox("Содержимое бэкапа заменит файлы выбранного iPod. Файлы, отсутствующие в бэкапе, будут удалены. Продолжить?",
                         "Восстановление", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) != wx.YES:
            return
        device = self.device

        def done(count):
            self.SetStatusText(f"Восстановлено файлов: {count}.")
            self.load_device()

        self._work("Восстановление iPod…", lambda progress: backend.restore_backup(device, folder, progress), done)


def main():
    app = wx.App(False)
    frame = MainFrame()
    frame.Show()
    app.MainLoop()


if __name__ == "__main__":
    main()
