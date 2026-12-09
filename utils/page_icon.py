import base64
from pathlib import Path
import shutil
import streamlit as st
import streamlit.components.v1 as components


@st.cache_resource
def _sync_static_icon(src: str = "assets/afisbot.png") -> str:
    src_path = Path(src)
    if not src_path.exists():
        return ""
    static_dir = Path("static")
    static_dir.mkdir(exist_ok=True)
    dst_path = static_dir / "afisbot.png"
    if not dst_path.exists():
        shutil.copyfile(src_path, dst_path)
    b64 = base64.b64encode(src_path.read_bytes()).decode("utf-8")
    return f"data:image/png;base64,{b64}"


def mount_root_icons(icon_path: str = "assets/afisbot.png") -> None:
    """Injects apple-touch-icon and favicon links into document <head>."""
    data_uri = _sync_static_icon(icon_path)
    if not data_uri:
        return
    components.html(
        f"""
        <script>
        (function() {{
            const doc = window.parent.document;
            const head = doc.head;
            const href = "{data_uri}";
            ["icon", "shortcut icon", "apple-touch-icon"].forEach(rel => {{
                let el = head.querySelector(`link[rel="${{rel}}"]`);
                if (!el) {{
                    el = doc.createElement("link");
                    el.rel = rel;
                    head.appendChild(el);
                }}
                el.href = href;
            }});
        }})();
        </script>
        """,
        height=0,
        width=0,
    )
