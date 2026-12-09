import re
import streamlit as st
import streamlit.components.v1 as components


def validate_strict_username(raw_username: str, is_taken: bool) -> tuple[bool, str, str]:
    clean_user = raw_username.replace(" ", "").lower()
    if len(clean_user) < 3:
        return False, clean_user, "⚠️ Please enter a username [at least 3 characters]."
    if not re.match(r"^[a-z0-9]+$", clean_user):
        return False, clean_user, "⚠️ Only small letters [a-z] and numbers [0-9] are allowed—no spaces or symbols."
    if is_taken:
        base_name = re.sub(r"\d+$", "", clean_user) or clean_user
        return (
            False,
            clean_user,
            f"❌ The username **'{clean_user}'** is already taken. You can only add numbers to differentiate [e.g., `{base_name}1` or `{base_name}2`].",
        )
    return True, clean_user, ""


def enforce_strict_input_js():
    st.markdown(
        """
        <style>
        div[data-testid="stTextInput"] input:not([type="password"]):not([data-is-secret="true"]),
        div[data-testid="stDialog"] input:not([type="password"]):not([data-is-secret="true"]) {
            text-transform: lowercase !important;
        }
        div[data-testid="stTextInput"] input[type="password"],
        div[data-testid="stTextInput"] input[data-is-secret="true"],
        div[data-testid="stDialog"] input[type="password"],
        div[data-testid="stDialog"] input[data-is-secret="true"] {
            text-transform: none !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    components.html(
        """
        <script>
        const nativeSetter = Object.getOwnPropertyDescriptor(window.parent.HTMLInputElement.prototype, "value").set;
        const isSecret = (inp) => {
            if (inp.dataset.isSecret === "true" || inp.type === "password") return true;
            const txt = ((inp.getAttribute("aria-label") || "") + " " + (inp.closest('[data-testid="stTextInput"]')?.innerText || "")).toLowerCase();
            return txt.includes("password") || txt.includes("pin") || txt.includes("secret") || txt.includes("token") || txt.includes("client id");
        };
        const commitToReact = (inp, val) => {
            if (inp._valueTracker) inp._valueTracker.setValue("__afis_force_sync_" + Math.random());
            nativeSetter.call(inp, val);
            inp.dataset.reactCommitted = val;
            inp.dispatchEvent(new Event("input", { bubbles: true }));
            inp.dispatchEvent(new Event("change", { bubbles: true }));
        };
        const syncInput = (inp, forceReact = false) => {
            const secret = isSecret(inp);
            if (secret) { inp.dataset.isSecret = "true"; inp.style.setProperty("text-transform", "none", "important"); }
            const raw = inp.value;
            const clean = secret ? raw.replace(/\\s+/g, "") : raw.toLowerCase().replace(/\\s+/g, "");
            if (raw !== clean) { commitToReact(inp, clean); }
            else if (forceReact && clean.length > 0 && inp.dataset.reactCommitted !== clean) { commitToReact(inp, clean); }
        };
        const syncAllNow = () => window.parent.document.querySelectorAll('div[data-testid="stTextInput"] input, div[data-testid="stDialog"] input').forEach(inp => syncInput(inp, true));
        const bindInputs = () => {
            window.parent.document.querySelectorAll('div[data-testid="stTextInput"] input, div[data-testid="stDialog"] input').forEach(inp => {
                if (inp.dataset.strictBound) return;
                inp.dataset.strictBound = "true";
                inp.addEventListener("keydown", (e) => { if (e.key === " " || e.code === "Space") e.preventDefault(); });
                inp.addEventListener("input", (e) => { if (e.isTrusted) { inp.dataset.reactCommitted = inp.value; syncInput(inp, false); } });
                inp.addEventListener("paste", () => setTimeout(syncAllNow, 30));
                inp.addEventListener("change", () => syncInput(inp, true));
                inp.addEventListener("blur", () => syncInput(inp, true));
            });
        };
        bindInputs();
        new MutationObserver(bindInputs).observe(window.parent.document.body, { childList: true, subtree: true });
        </script>
        """,
        height=0,
    )
