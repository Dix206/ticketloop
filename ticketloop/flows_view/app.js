/* global mermaid */
const DATA = JSON.parse(document.getElementById("flows-data").textContent);
const diagrams = Object.fromEntries(DATA.diagrams.map((diagram) => [diagram.id, diagram]));

const KIND = {
  state: "Schritt",
  ask: "Frage",
  job: "Job",
  action: "Aktion (ohne Slot)",
  handoff: "Übergabe an einen Menschen",
  agent: "Agent",
  abschluss: "Abschluss",
  waits: "wartet",
  foreign: "Unter-Workflow",
  ticket: "Ticket",
  ended: "Ende",
};

const KIND_ORDER = ["ask", "action", "job", "handoff", "state", "agent", "abschluss", "waits", "foreign", "ended", "ticket"];

const MIN_ZOOM = 0.15;
const MAX_ZOOM = 4;
const ZOOM_STEP = 1.12;

const state = {
  trail: [],
  renderToken: 0,
  camera: {},
};

const MERMAID_BASE = {
  startOnLoad: false,
  securityLevel: "loose",
  theme: "base",
  flowchart: { curve: "linear", htmlLabels: true },
  themeVariables: { lineColor: "#3f3f46", clusterBkg: "#f3faff", clusterBorder: "#bae6fd" },
};

function mermaidFor(layout) {
  mermaid.initialize({
    ...MERMAID_BASE,
    layout,
    flowchart: { ...MERMAID_BASE.flowchart, defaultRenderer: layout },
  });
}

mermaidFor("elk");

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "on" && typeof value === "function") node.addEventListener("click", value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child == null || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

function byId(diagram, id) {
  return diagram.nodes.find((node) => node.id === id) || null;
}

function outgoing(diagram, id) {
  return diagram.edges.filter((edge) => edge.from === id);
}

function currentFrame() {
  return state.trail[state.trail.length - 1];
}

function currentDiagram() {
  return diagrams[currentFrame().diagramId];
}

function chipName(diagram, node) {
  if (node.kind === "foreign" && node.href && diagrams[node.href]) return diagrams[node.href].short;
  return node.title;
}

function explanation(node) {
  const detail = (node.detail || "").trim();
  const summary = (node.summary || "").trim();
  if (!detail) return summary;
  if (!summary) return detail;
  if (detail.includes(summary)) return detail;
  if (summary.includes(detail)) return summary;
  return summary.length > detail.length ? summary : detail;
}

function crossLinks(thenText) {
  if (!thenText) return [];
  const found = [];
  const pattern = /`(standalone-pr|sub-pr|ticket|epic):([a-z0-9-]+)`/g;
  let match = pattern.exec(thenText);
  while (match) {
    const diagram = DATA.diagrams.find((item) => item.id === match[1] || item.id.startsWith(`${match[1]}-`));
    const node = diagram && diagram.nodes.find((item) => item.title === match[2] && item.kind !== "ask" && item.kind !== "ended");
    if (diagram && node) found.push({ diagramId: diagram.id, nodeId: node.id, label: `${diagram.short} / ${node.title}` });
    match = pattern.exec(thenText);
  }
  return found;
}

function limitRows(node) {
  return (node.rows || []).filter((row) => row.guard || row.limit || crossLinks(row.then).length);
}

function openTarget(diagram, node) {
  if (node.href && node.href !== diagram.id && diagrams[node.href]) return diagrams[node.href];
  if (node.kind === "job") {
    return DATA.diagrams.find((item) => item.group === "job" && item.id === node.title && item.id !== diagram.id) || null;
  }
  return null;
}

function hashFor(trail) {
  const frame = trail[trail.length - 1];
  return frame.via ? `#${frame.diagramId}/${frame.via}` : `#${frame.diagramId}`;
}

function syncHash(push) {
  const url = hashFor(state.trail);
  const snapshot = JSON.parse(JSON.stringify(state.trail));
  if (push) history.pushState({ trail: snapshot }, "", url);
  else history.replaceState({ trail: snapshot }, "", url);
}

function go(trail, options = {}) {
  state.trail = trail;
  syncHash(options.push !== false);
  render(options);
}

function onSelect(id) {
  currentFrame().via = id;
  syncHash(false);
  const diagram = currentDiagram();
  const host = document.querySelector(".diagram");
  const layout = document.querySelector(".layout");
  const path = document.querySelector(".path");
  if (host) markSelected(host, id);
  if (layout) {
    const old = layout.querySelector(".inspector");
    old?.replaceWith(renderInspector(diagram));
  }
  if (path) path.replaceWith(renderPath());
}

function onOpen(diagram, node) {
  const target = openTarget(diagram, node);
  if (!target) return;
  const trail = state.trail.map((frame) => ({ ...frame }));
  trail[trail.length - 1] = { ...trail[trail.length - 1], via: node.id };
  trail.push({ diagramId: target.id, via: null });
  go(trail, { push: true, scrollTop: true });
}

function onJump(diagramId) {
  go([{ diagramId, via: null }], { push: true, scrollTop: true });
}

function onCrumb(index, via) {
  const trail = state.trail.slice(0, index + 1).map((frame) => ({ ...frame }));
  trail[index] = { ...trail[index], via };
  go(trail, { push: true, scrollTop: !via });
}

function jumpTo(link) {
  const trail = state.trail.map((frame) => ({ ...frame }));
  trail.push({ diagramId: link.diagramId, via: link.nodeId });
  go(trail, { push: true });
}

function crumbs(trail) {
  const items = [];
  trail.forEach((frame, index) => {
    const diagram = diagrams[frame.diagramId];
    const next = trail[index + 1];
    const lastLabel = items.length ? items[items.length - 1].label : "";
    if (lastLabel !== diagram.short) items.push({ label: diagram.short, index, via: null });
    if (!frame.via) return;
    const node = byId(diagram, frame.via);
    if (!node) return;
    const label = chipName(diagram, node);
    const nextSame = next && diagrams[next.diagramId].short === label;
    if (nextSame) return;
    if (items[items.length - 1].label === label) return;
    items.push({ label, index, via: frame.via });
  });
  return items;
}

function usedKinds() {
  const used = new Set(DATA.diagrams.flatMap((diagram) => diagram.nodes.map((node) => node.kind)));
  return KIND_ORDER.filter((kind) => used.has(kind));
}

function nodeIdFromSvgGroup(groupId, nodeIds) {
  const match = /^(?:flowchart|state)-(.+)-\d+$/.exec(groupId);
  if (match && nodeIds.includes(match[1])) return match[1];
  let best = "";
  for (const id of nodeIds) {
    if (groupId.includes(`-${id}-`) && id.length >= best.length) best = id;
  }
  return best || null;
}

const SVG_NS = "http://www.w3.org/2000/svg";

function raiseNodes(svg) {
  const nodes = svg.querySelector("g.nodes");
  if (nodes) nodes.parentNode.appendChild(nodes);
}

function addEdgeHitPaths(svg) {
  for (const path of [...svg.querySelectorAll("path.flowchart-link")]) {
    if (path.previousElementSibling?.classList.contains("edge-hit")) continue;
    const hit = path.cloneNode(false);
    hit.removeAttribute("marker-end");
    hit.removeAttribute("marker-start");
    hit.setAttribute("class", "edge-hit");
    hit.setAttribute("fill", "none");
    hit.setAttribute("stroke", "transparent");
    hit.setAttribute("stroke-width", "18");
    hit.setAttribute("pointer-events", "stroke");
    path.parentNode.insertBefore(hit, path);
  }
}

function wrapNodes(svg) {
  for (const group of svg.querySelectorAll("g.node")) {
    if (group.querySelector(":scope > g.node-scale")) continue;
    const inner = document.createElementNS(SVG_NS, "g");
    inner.setAttribute("class", "node-scale");
    while (group.firstChild) inner.appendChild(group.firstChild);
    group.appendChild(inner);
  }
}

function retargetClassDefs(svg) {
  const style = svg.querySelector("style");
  if (!style) return;
  style.textContent = style.textContent.replace(
    /\.(state|ask|job|action|handoff|agent|abschluss|waits|foreign|ticket|ended)\s*>\s*\*/g,
    ".$1 .node-scale > *",
  );
}

function wireEdgeHover(svg) {
  for (const path of svg.querySelectorAll("path.flowchart-link")) {
    const hit = path.previousElementSibling?.classList.contains("edge-hit") ? path.previousElementSibling : null;
    const label = path.nextElementSibling;
    const labelGroup = label && label.classList.contains("edgeLabel") ? label : null;
    const on = () => {
      path.classList.add("is-hot");
      hit?.classList.add("is-hot");
      labelGroup?.classList.add("is-hot");
    };
    const off = () => {
      path.classList.remove("is-hot");
      hit?.classList.remove("is-hot");
      labelGroup?.classList.remove("is-hot");
    };
    path.addEventListener("pointerenter", on);
    path.addEventListener("pointerleave", off);
    if (hit) {
      hit.addEventListener("pointerenter", on);
      hit.addEventListener("pointerleave", off);
    }
    if (labelGroup) {
      labelGroup.addEventListener("pointerenter", on);
      labelGroup.addEventListener("pointerleave", off);
    }
  }
}

function markSelected(host, nodeId) {
  for (const group of host.querySelectorAll("svg g.node")) {
    group.classList.toggle("is-selected", Boolean(nodeId) && group.id.includes(`-${nodeId}-`));
  }
}

function svgSize(svg) {
  const vb = svg.viewBox && svg.viewBox.baseVal;
  if (vb && vb.width && vb.height) return { width: vb.width, height: vb.height };
  try {
    const box = svg.getBBox();
    if (box.width && box.height) return { width: box.width, height: box.height };
  } catch (_) {
    /* empty svg */
  }
  return { width: svg.clientWidth || 800, height: svg.clientHeight || 600 };
}

function normalizeSvg(svg) {
  const size = svgSize(svg);
  svg.removeAttribute("style");
  svg.setAttribute("width", String(size.width));
  svg.setAttribute("height", String(size.height));
  return size;
}

function cameraOf(diagramId) {
  return state.camera[diagramId] || null;
}

function saveCamera(diagramId, camera) {
  state.camera[diagramId] = { x: camera.x, y: camera.y, scale: camera.scale };
}

function applyCamera(world, camera) {
  world.style.transform = `translate(${camera.x}px, ${camera.y}px) scale(${camera.scale})`;
}

function fitCamera(viewport, size) {
  const pad = 28;
  const vw = Math.max(viewport.clientWidth - pad * 2, 40);
  const vh = Math.max(viewport.clientHeight - pad * 2, 40);
  const scale = Math.min(vw / size.width, vh / size.height, 1);
  return {
    scale,
    x: (viewport.clientWidth - size.width * scale) / 2,
    y: (viewport.clientHeight - size.height * scale) / 2,
  };
}

function zoomAt(viewport, camera, clientX, clientY, nextScale) {
  const rect = viewport.getBoundingClientRect();
  const mx = clientX - rect.left;
  const my = clientY - rect.top;
  const scale = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, nextScale));
  const worldX = (mx - camera.x) / camera.scale;
  const worldY = (my - camera.y) / camera.scale;
  return {
    scale,
    x: mx - worldX * scale,
    y: my - worldY * scale,
  };
}

function attachPanZoom(viewport, world, diagramId, size) {
  let camera = cameraOf(diagramId) || fitCamera(viewport, size);
  applyCamera(world, camera);
  saveCamera(diagramId, camera);

  const setCamera = (next) => {
    camera = next;
    applyCamera(world, camera);
    saveCamera(diagramId, camera);
  };

  const zoomBar = el("div", { class: "zoom-bar", "aria-label": "Zoom" }, [
    el("button", { type: "button", title: "Herauszoomen", on: () => {
      const rect = viewport.getBoundingClientRect();
      setCamera(zoomAt(viewport, camera, rect.left + rect.width / 2, rect.top + rect.height / 2, camera.scale / ZOOM_STEP));
    } }, "−"),
    el("button", { type: "button", title: "Einpassen", on: () => setCamera(fitCamera(viewport, size)) }, "⤢"),
    el("button", { type: "button", title: "Hineinzoomen", on: () => {
      const rect = viewport.getBoundingClientRect();
      setCamera(zoomAt(viewport, camera, rect.left + rect.width / 2, rect.top + rect.height / 2, camera.scale * ZOOM_STEP));
    } }, "+"),
  ]);
  viewport.append(zoomBar);

  viewport.addEventListener("wheel", (event) => {
    event.preventDefault();
    const factor = event.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP;
    setCamera(zoomAt(viewport, camera, event.clientX, event.clientY, camera.scale * factor));
  }, { passive: false });

  let drag = null;
  viewport.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 && event.button !== 1) return;
    drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: camera.x,
      originY: camera.y,
      moved: false,
      target: event.target,
    };
    try {
      viewport.setPointerCapture(event.pointerId);
    } catch (_) {
      /* synthetic events have no real pointer */
    }
  });

  viewport.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    if (!drag.moved) {
      drag.moved = true;
      viewport.classList.add("is-panning");
      window.getSelection()?.removeAllRanges();
    }
    event.preventDefault();
    setCamera({ scale: camera.scale, x: drag.originX + dx, y: drag.originY + dy });
  });

  viewport.addEventListener("selectstart", (event) => {
    event.preventDefault();
  });

  const endDrag = (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const wasPan = drag.moved;
    const target = drag.target;
    drag = null;
    viewport.classList.remove("is-panning");
    if (wasPan) return;
    const group = target && target.closest ? target.closest("svg g.node") : null;
    if (!group) return;
    const diagram = diagrams[diagramId];
    const nodeId = nodeIdFromSvgGroup(group.id, diagram.nodes.map((node) => node.id));
    if (nodeId) onSelect(nodeId);
  };

  viewport.addEventListener("pointerup", endDrag);
  viewport.addEventListener("pointercancel", endDrag);
}

async function drawMermaid(host, diagram, selectedId, token) {
  const holder = document.createElement("pre");
  holder.className = "mermaid";
  holder.textContent = diagram.mermaid;
  host.replaceChildren(holder);
  try {
    mermaidFor(diagram.layout || "elk");
    await mermaid.run({ nodes: [holder] });
    if (token !== state.renderToken) return;
    const svg = host.querySelector("svg");
    if (!svg) throw new Error("Kein SVG vom Diagramm");
    const size = normalizeSvg(svg);
    raiseNodes(svg);
    addEdgeHitPaths(svg);
    wrapNodes(svg);
    retargetClassDefs(svg);
    wireEdgeHover(svg);
    const world = el("div", { class: "diagram-world" });
    world.append(svg);
    host.replaceChildren(world);
    markSelected(host, selectedId);
    requestAnimationFrame(() => {
      if (token !== state.renderToken) return;
      attachPanZoom(host, world, diagram.id, size);
      markSelected(host, selectedId);
    });
  } catch (error) {
    if (token !== state.renderToken) return;
    host.replaceChildren(el("p", { class: "invite" }, String(error.message || error)));
    console.error(error);
  }
}

function section(title, content) {
  return el("section", { class: "detail" }, [el("h3", {}, title), content]);
}

function definitionList(entries) {
  const list = el("dl", {});
  for (const [name, value] of Object.entries(entries)) {
    if (!value || value === "–") continue;
    list.append(el("dt", {}, name), el("dd", {}, value));
  }
  return list;
}

function settingsList(settings) {
  const list = el("dl", {});
  for (const item of settings) {
    list.append(el("dt", {}, item.key), el("dd", {}, [el("strong", {}, item.value), item.meaning ? ` · ${item.meaning}` : ""]));
  }
  return list;
}

function renderInspector(diagram) {
  const box = el("aside", { class: "inspector" });
  const node = diagram && currentFrame().via ? byId(diagram, currentFrame().via) : null;
  if (!node) {
    box.append(el("p", { class: "invite" }, "Klick auf eine Node im Diagramm. Rechts stehen Bedingung und nächste Schritte."));
    return box;
  }
  box.append(el("p", { class: "kindline" }, [
    el("span", { class: "swatch", "data-kind": node.kind }),
    KIND[node.kind] || node.kind,
  ]));
  box.append(el("h2", {}, node.kind === "foreign" ? node.title : chipName(diagram, node)));
  const text = explanation(node);
  if (text) box.append(el("p", {}, text));
  if (node.effect) box.append(section("Wirkung", el("p", {}, node.effect)));
  if (node.settings && node.settings.length) box.append(section("Einstellungen", settingsList(node.settings)));
  if (node.jobinfo && Object.keys(node.jobinfo).length) box.append(section(`Job ${node.job}`, definitionList(node.jobinfo)));
  if (node.outside) box.append(el("p", {}, [el("span", { class: "k" }, "Von außen. "), node.outside]));
  if (node.note && (!text || !text.includes(node.note))) box.append(el("p", {}, node.note));
  const target = openTarget(diagram, node);
  if (node.does === "host") box.append(el("p", {}, "Der Host entscheidet, kein Agent."));
  if (node.limit) box.append(el("p", { class: "limit" }, [el("span", { class: "k" }, "Limit. "), node.limit]));
  for (const row of limitRows(node)) {
    const bits = [row.guard, row.limit].filter(Boolean).join(", ");
    if (bits) box.append(el("p", { class: "limit" }, bits));
    for (const link of crossLinks(row.then)) {
      box.append(el("button", { type: "button", class: "next", on: () => jumpTo(link) }, link.label));
    }
  }
  if (target) {
    box.append(el("button", { type: "button", class: "open", "data-kind": node.kind, on: () => onOpen(diagram, node) }, `${target.short} öffnen`));
  }
  for (const edge of outgoing(diagram, node.id)) {
    const targetNode = byId(diagram, edge.to);
    if (!targetNode) continue;
    const name = chipName(diagram, targetNode);
    const label = edge.label ? `${edge.label} → ${name}` : name;
    box.append(el("button", { type: "button", class: "next", on: () => onSelect(edge.to) }, label));
  }
  return box;
}

function renderStage(diagram, token) {
  const stage = el("section", { class: "stage", "aria-label": diagram.title });
  const head = el("div", { class: "stage-head" });
  head.append(el("h2", {}, diagram.title));
  stage.append(head);
  const diagramBox = el("div", { class: "diagram", "aria-label": "Diagramm" });
  stage.append(diagramBox);
  drawMermaid(diagramBox, diagram, currentFrame().via, token);
  return stage;
}

const SIDE_GROUPS = [
  ["tick", "Workflows"],
  ["job", "Jobs"],
];

function renderSide() {
  const side = el("nav", { class: "side", "aria-label": "Abläufe" });
  const here = currentFrame().diagramId;
  for (const [group, label] of SIDE_GROUPS) {
    const items = DATA.diagrams.filter((item) => item.group === group);
    if (!items.length) continue;
    side.append(el("div", { class: "group" }, label));
    for (const diagram of items) {
      side.append(el("button", {
        type: "button",
        "aria-current": diagram.id === here ? "page" : false,
        title: diagram.title,
        on: () => onJump(diagram.id),
      }, diagram.short));
    }
  }
  return side;
}

function renderPath() {
  const nav = el("nav", { class: "path", "aria-label": "Pfad" });
  const items = crumbs(state.trail);
  items.forEach((item, position) => {
    if (position) nav.append(el("span", { class: "sep" }, "/"));
    const last = position === items.length - 1;
    if (last) {
      nav.append(el("span", { "aria-current": "page" }, item.label));
      return;
    }
    nav.append(el("button", { type: "button", on: () => onCrumb(item.index, item.via) }, item.label));
  });
  return nav;
}

function renderTop() {
  const top = el("header", { class: "top" });
  top.append(el("div", { class: "brand" }, [
    el("h1", {}, DATA.title || "flows"),
    el("p", { class: "sub" }, "Agent loop"),
    el("a", { href: "FLOWS.md" }, "FLOWS.md"),
  ]));
  const legend = el("ul", { class: "legend" });
  for (const kind of usedKinds()) {
    legend.append(el("li", {}, [el("span", { class: "swatch", "data-kind": kind }), KIND[kind]]));
  }
  if (DATA.diagrams.some((diagram) => /subgraph container/.test(diagram.mermaid))) {
    legend.append(el("li", { title: "Die Sandbox: der isolierte Run-Container ohne GitHub-Zugang, in dem Agent und Prüfungen laufen" }, [
      el("span", { class: "swatch", "data-kind": "container" }),
      "Im Container (Sandbox)",
    ]));
  }
  top.append(legend);
  return top;
}

function render(options = {}) {
  const diagram = currentDiagram();
  const token = ++state.renderToken;
  const root = el("div", { id: "app" });
  root.append(renderTop());
  const layout = el("div", { class: "layout" });
  layout.append(renderSide());
  layout.append(renderStage(diagram, token));
  layout.append(renderInspector(diagram));
  root.append(layout);
  root.append(renderPath());
  document.body.replaceChildren(root);
  const stage = document.querySelector(".stage");
  if (options.scrollTop && stage) stage.scrollTop = 0;
}

function trailFromHash() {
  const raw = location.hash.replace(/^#/, "");
  const fallback = DATA.diagrams.find((item) => item.group === "tick")?.id
    || DATA.diagrams[0]?.id;
  if (!raw) return [{ diagramId: fallback, via: null }];
  const slash = raw.indexOf("/");
  const diagramId = slash === -1 ? raw : raw.slice(0, slash);
  const nodeId = slash === -1 ? "" : raw.slice(slash + 1);
  if (!diagrams[diagramId]) return [{ diagramId: fallback, via: null }];
  const via = nodeId && byId(diagrams[diagramId], nodeId) ? nodeId : null;
  return [{ diagramId, via }];
}

window.addEventListener("popstate", (event) => {
  if (!event.state || !event.state.trail) return;
  state.trail = event.state.trail;
  render({ scrollTop: !currentFrame().via });
});

state.trail = trailFromHash();
history.replaceState({ trail: JSON.parse(JSON.stringify(state.trail)) }, "", hashFor(state.trail));
render();
