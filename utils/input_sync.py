import re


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
            f"❌ The username '{clean_user}' is already taken. You can only add numbers to differentiate [e.g., {base_name}1 or {base_name}2].",
        )
    return True, clean_user, ""
