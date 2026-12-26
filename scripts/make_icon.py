"""Write assets/airbridge.ico (desktop / Start-menu shortcuts) and, with --ipad, the iPad app's icon."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from airbridge.app import theme  # noqa: E402

SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def main() -> None:
    app = QGuiApplication([])  # noqa: F841  (painting needs a GUI application object)
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    images = []
    for size in SIZES:
        png = assets / f"_icon_{size}.png"
        theme.draw_icon(size).save(str(png), "PNG")
        images.append(Image.open(png).convert("RGBA"))
    largest = images[-1]
    largest.save(assets / "airbridge.ico", format="ICO", sizes=[(s, s) for s in SIZES],
                 append_images=images[:-1])
    largest.save(assets / "airbridge.png")
    for size in SIZES:
        (assets / f"_icon_{size}.png").unlink(missing_ok=True)
    # iPadOS rounds the corners itself and wants no transparency
    ipad = ROOT / "ipad-app" / "AirBridge" / "Assets.xcassets" / "AppIcon.appiconset" / "icon.png"
    ipad.parent.mkdir(parents=True, exist_ok=True)
    if "--ipad" in sys.argv:
        theme.draw_icon(1024, square=True).save(str(ipad), "PNG")
        Image.open(ipad).convert("RGB").save(ipad, optimize=True)
    print("wrote", assets / "airbridge.ico")


if __name__ == "__main__":
    main()
