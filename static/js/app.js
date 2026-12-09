function toggleDrawer(open) {
  document.body.classList.toggle("drawer-open", open);
}

function openModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.add("open");
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.remove("open");
}

function copyText(text, btnEl) {
  const done = () => {
    const orig = btnEl.textContent;
    btnEl.textContent = "✅ Copied";
    setTimeout(() => { btnEl.textContent = orig; }, 1800);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done);
  } else {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    done();
  }
}

document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("input[data-strict='lower']").forEach((inp) => {
    inp.addEventListener("input", () => {
      inp.value = inp.value.toLowerCase().replace(/\s+/g, "");
    });
  });
  document.querySelectorAll("input[data-strict='nospace']").forEach((inp) => {
    inp.addEventListener("input", () => {
      inp.value = inp.value.replace(/\s+/g, "");
    });
  });
});
