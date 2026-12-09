import streamlit as st
import streamlit.components.v1 as components


def disable_mobile_zoom() -> None:
    st.markdown(
        """
        <style>
        html, body, [data-testid="stApp"], [data-testid="stAppViewContainer"] {
            touch-action: pan-x pan-y !important;
        }
        input, textarea, select {
            font-size: 16px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    components.html(
        """
        <script>
        (function lockViewportZoom() {
            const doc = window.parent.document;
            let vp = doc.querySelector('meta[name="viewport"]');
            if (!vp) {
                vp = doc.createElement("meta");
                vp.name = "viewport";
                if (doc.head) doc.head.appendChild(vp);
            }
            vp.setAttribute(
                "content",
                "width=device-width, initial-scale=1.0, maximum-scale=1.0, minimum-scale=1.0, user-scalable=no"
            );
            doc.addEventListener("touchstart", function(e) {
                if (e.touches.length > 1) e.preventDefault();
            }, { passive: false });
            doc.addEventListener("gesturestart", function(e) {
                e.preventDefault();
            }, { passive: false });
        })();
        </script>
        """,
        height=0,
    )
