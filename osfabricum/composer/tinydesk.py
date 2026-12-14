"""Configure Openbox and tint2 for TinyDesk."""

from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

_NAMESPACE = "{http://openbox.org/3.4/menu}"
_RC_NAMESPACE = "{http://openbox.org/3.4/rc}"
_MENU_FILES = ("etc/xdg/openbox/menu.xml", "root/.config/openbox/menu.xml")
_RC_FILES = ("etc/xdg/openbox/rc.xml", "root/.config/openbox/rc.xml")
_DESKTOP_LOGO = "usr/share/backgrounds/tinydesk/desktop-logo.png"
_DESKTOP_BACKGROUND = "#183c2c"
_CLEARLOOKS = "usr/share/themes/Clearlooks/openbox-3/themerc"
_WINDOW_BUTTON_WIDTH = 28
_WINDOW_BUTTONS = (
    ("Iconify", "Iconify"),
    ("Maximize", "ToggleMaximize"),
    ("Close", "Close"),
)
_APPLICATIONS = (
    ("xcalc", "Calculator (xcalc)", "/usr/bin/xcalc"),
    (
        "tinydesk-view-image",
        "Image Viewer (xli)",
        'xterm -T "Image Viewer" -e /usr/bin/tinydesk-view-image',
    ),
    ("nnn", "File Manager (nnn)", 'xterm -T "File Manager" -e /usr/bin/nnn'),
    ("dillo", "Web Browser (Dillo)", "/usr/bin/dillo"),
    ("tinydesk-settings", "Settings", "/usr/bin/tinydesk-settings"),
)


def configure_application_menu(stage_dir: Path) -> None:
    """Customize both stock menus before applying any user overlays."""
    installed = [
        (label, command)
        for binary, label, command in _APPLICATIONS
        if (stage_dir / "usr/bin" / binary).is_file()
    ]
    for relative in _MENU_FILES:
        menu_file = stage_dir / relative
        if not menu_file.is_file():
            continue
        tree = ET.parse(menu_file)
        menu = tree.getroot().find(f"{_NAMESPACE}menu[@id='root-menu']")
        if menu is None:
            continue
        if menu.get("label") == "Openbox":
            menu.set("label", "Applications")
        for item in menu.findall(f"{_NAMESPACE}item"):
            if any(
                action.get("name") in {"Reconfigure", "Exit"}
                for action in item.findall(f"{_NAMESPACE}action")
            ):
                menu.remove(item)
        existing = {item.get("label") for item in menu.findall(f"{_NAMESPACE}item")}
        index = next(
            (index for index, item in enumerate(menu) if item.tag == f"{_NAMESPACE}separator"),
            len(menu),
        )
        for label, command in installed:
            if label in existing:
                continue
            item = ET.Element(f"{_NAMESPACE}item", {"label": label})
            action = ET.SubElement(item, f"{_NAMESPACE}action", {"name": "Execute"})
            ET.SubElement(action, f"{_NAMESPACE}command").text = command
            menu.insert(index, item)
            index += 1
        if len(menu) and menu[-1].tag == f"{_NAMESPACE}separator":
            del menu[-1]
        ET.indent(tree)
        tree.write(menu_file, encoding="utf-8", xml_declaration=True)


def configure_desktop_background(stage_dir: Path) -> None:
    """Set the wallpaper from Openbox after the initial X session background."""
    session = stage_dir / "root/.xinitrc"
    autostart = stage_dir / "etc/xdg/openbox/autostart"
    solid_background = f"xsetroot -solid '{_DESKTOP_BACKGROUND}'"
    logo_background = solid_background
    if autostart.is_file() and (stage_dir / "usr/bin/xli").is_file():
        source = Path(__file__).with_name("assets") / "desktop-logo-transparent.png"
        target = stage_dir / _DESKTOP_LOGO
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        # Match the PNG's alpha background and the border in display RGB.
        logo_background = (
            f"/usr/bin/xli -quiet -onroot -gamma 2.2 -background '{_DESKTOP_BACKGROUND}' "
            f"-border '{_DESKTOP_BACKGROUND}' -at 20,20 -clip 114,115,762,760 "
            f"-zoom 13 /{_DESKTOP_LOGO} || {solid_background}"
        )

    for script, background in ((session, solid_background), (autostart, logo_background)):
        if script.is_file():
            script.write_text(
                script.read_text().replace(
                    "xsetroot -solid '#1a1a2e' &",
                    background,
                )
            )


def configure_openbox(stage_dir: Path) -> None:
    """Customize the stock TinyDesk desktop, theme and Openbox bindings."""
    configure_desktop_background(stage_dir)

    theme_file = stage_dir / _CLEARLOOKS
    if theme_file.is_file():
        theme = theme_file.read_text()
        has_width = any(
            line.partition(":")[0].strip() == "window.button.width" for line in theme.splitlines()
        )
        if not has_width:
            theme_file.write_text(
                f"{theme.rstrip()}\n\nwindow.button.width: {_WINDOW_BUTTON_WIDTH}\n"
            )

    for relative in _RC_FILES:
        config = stage_dir / relative
        if not config.is_file():
            continue
        tree = ET.parse(config)
        mouse = tree.getroot().find(f"{_RC_NAMESPACE}mouse")
        if mouse is None:
            mouse = ET.SubElement(tree.getroot(), f"{_RC_NAMESPACE}mouse")
        changed = False
        for name, action_name in _WINDOW_BUTTONS:
            context = mouse.find(f"{_RC_NAMESPACE}context[@name='{name}']")
            if context is None:
                context = ET.SubElement(mouse, f"{_RC_NAMESPACE}context", {"name": name})
            if (
                context.find(f"{_RC_NAMESPACE}mousebind[@button='Left'][@action='Click']")
                is not None
            ):
                continue
            binding = ET.SubElement(
                context,
                f"{_RC_NAMESPACE}mousebind",
                {"button": "Left", "action": "Click"},
            )
            ET.SubElement(binding, f"{_RC_NAMESPACE}action", {"name": action_name})
            changed = True
        root = mouse.find(f"{_RC_NAMESPACE}context[@name='Root']")
        if root is None:
            root = ET.SubElement(mouse, f"{_RC_NAMESPACE}context", {"name": "Root"})
        if root.find(f"{_RC_NAMESPACE}mousebind[@button='Right'][@action='Press']") is None:
            binding = ET.SubElement(
                root,
                f"{_RC_NAMESPACE}mousebind",
                {"button": "Right", "action": "Press"},
            )
            action = ET.SubElement(binding, f"{_RC_NAMESPACE}action", {"name": "ShowMenu"})
            ET.SubElement(action, f"{_RC_NAMESPACE}menu").text = "root-menu"
            changed = True
        keyboard = tree.getroot().find(f"{_RC_NAMESPACE}keyboard")
        if keyboard is None:
            keyboard = ET.SubElement(tree.getroot(), f"{_RC_NAMESPACE}keyboard")
        if keyboard.find(f"{_RC_NAMESPACE}keybind[@key='A-F1']") is None:
            binding = ET.SubElement(keyboard, f"{_RC_NAMESPACE}keybind", {"key": "A-F1"})
            action = ET.SubElement(binding, f"{_RC_NAMESPACE}action", {"name": "ShowMenu"})
            ET.SubElement(action, f"{_RC_NAMESPACE}menu").text = "root-menu"
            changed = True
        if changed:
            ET.indent(tree)
            tree.write(config, encoding="utf-8", xml_declaration=True)


def configure_panel(stage_dir: Path) -> None:
    """Start tint2 as part of the TinyDesk X session."""
    if not (stage_dir / "usr/bin/tint2").is_file():
        return
    session = stage_dir / "root/.xinitrc"
    if session.is_file():
        start = "exec openbox-session"
        session.write_text(
            session.read_text().replace(
                start,
                "(sleep 1; exec /usr/bin/tint2 -c /etc/tint2/tint2rc) "
                "> /tmp/tint2.log 2>&1 &\n" + start,
                1,
            )
        )
