"""Bounded DOM element snapshot script; no arbitrary model JavaScript."""

ELEMENT_SNAPSHOT_SCRIPT = r"""
() => {
  const selector = "a,button,input,textarea,select,[role=button],[role=link],[role=textbox]";
  const nodes = Array.from(document.querySelectorAll(selector));
  const visible = [];
  for (const el of nodes) {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" ||
        el.getAttribute("aria-hidden") === "true") continue;
    visible.push(el);
    if (visible.length >= 200) break;
  }
  return visible.map((el, index) => {
    const id = `e${index + 1}`;
    el.setAttribute("data-krelcode-element-id", id);
    const text = (el.innerText || el.getAttribute("aria-label") ||
                  el.getAttribute("title") || "").trim().slice(0, 300);
    return {
      id,
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute("role") || "",
      label: text,
      type: el.getAttribute("type") || "",
      name: el.getAttribute("name") || "",
      placeholder: el.getAttribute("placeholder") || "",
      href: el.href || ""
    };
  });
}
"""

__all__ = ["ELEMENT_SNAPSHOT_SCRIPT"]
