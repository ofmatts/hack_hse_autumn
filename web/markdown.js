import { Marked } from "./vendor/marked.js";
import DOMPurify from "./vendor/purify.js";
import { el } from "./ui.js";

const escapeHTML = text => text.replace(/[&<>"']/g, char => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[char]);

const parser = new Marked({
  gfm: true,
  breaks: true,
  renderer: {
    // Model output and source excerpts may contain HTML. Show it as text.
    html({ text }) { return escapeHTML(text); },
    image({ text }) { return escapeHTML(text); },
  },
});

function addCitations(root, citation) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    if (!walker.currentNode.parentElement.closest("pre, code, a")) nodes.push(walker.currentNode);
  }
  for (const node of nodes) {
    const matches = [...node.data.matchAll(/\[(S-[0-9a-f]{16})\]/g)];
    if (!matches.length) continue;
    const fragment = document.createDocumentFragment();
    let offset = 0;
    for (const match of matches) {
      fragment.append(document.createTextNode(node.data.slice(offset, match.index)));
      fragment.append(citation(match[1]) ?? document.createTextNode(match[0]));
      offset = match.index + match[0].length;
    }
    fragment.append(document.createTextNode(node.data.slice(offset)));
    node.parentElement.closest("p, li, td, th, h3, h4, h5, h6")?.classList.add("claim");
    node.replaceWith(fragment);
  }
}

export function setMarkdown(root, text, { citation, headingLevel = 3 } = {}) {
  const content = DOMPurify.sanitize(parser.parse(text ?? ""), {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: ["p", "br", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "del", "a", "ul", "ol", "li",
      "blockquote", "pre", "code", "hr", "table", "thead", "tbody", "tr", "th", "td", "input"],
    ALLOWED_ATTR: ["href", "title", "start", "align", "type", "checked", "disabled"],
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
  });
  // Keep document headings below the containing application section.
  for (const heading of content.querySelectorAll("h1, h2, h3, h4, h5, h6")) {
    const level = Math.min(6, Number(heading.tagName.slice(1)) + headingLevel - 1);
    const replacement = el(`h${level}`);
    replacement.append(...heading.childNodes);
    heading.replaceWith(replacement);
  }
  for (const link of content.querySelectorAll("a")) {
    const href = link.getAttribute("href");
    try {
      const url = new URL(href ?? "", document.baseURI);
      if (!href || !["http:", "https:", "mailto:"].includes(url.protocol) || url.username || url.password) {
        link.replaceWith(...link.childNodes);
        continue;
      }
      if (!href.startsWith("#")) {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      }
    } catch {
      link.replaceWith(...link.childNodes);
    }
  }
  for (const input of content.querySelectorAll("input")) {
    input.type = "checkbox";
    input.disabled = true;
  }
  for (const table of content.querySelectorAll("table")) {
    const wrapper = el("div", "markdown-table");
    wrapper.tabIndex = 0;
    wrapper.setAttribute("role", "region");
    wrapper.setAttribute("aria-label", "Таблица — прокрутка по горизонтали");
    table.replaceWith(wrapper);
    wrapper.append(table);
  }
  root.classList.add("markdown");
  root.replaceChildren(content);
  if (citation) addCitations(root, citation);
  return root;
}

export function markdown(text, options) {
  return setMarkdown(el("div"), text, options);
}
