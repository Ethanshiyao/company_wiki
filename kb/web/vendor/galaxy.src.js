// WebGL 知识星系(three.js + UnrealBloom)—— 打包成单个自包含文件供零构建的 index.html 用。
// 暴露 window.__galaxy = { mount(container, data, cb), unmount() }。cb = { onSelect(id), onHover(node|null, x, y) }。
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';

const KIND = {
  Experience: '#e6ecff', Engineering: '#7fb0ff', Research: '#ff9e7a',
  Decision: '#ffd27a', Contract: '#7ff0d0', Person: '#c6a6ff', '?': '#7c869c',
};
const isDoc = (id) => /^(经验|工程转化|调研)\//.test(id);

let R;   // 当前运行实例(便于 unmount 清理)

// ---- 程序化纹理(canvas)----
function starTexture() {
  const c = document.createElement('canvas'); c.width = c.height = 128;
  const x = c.getContext('2d'), g = x.createRadialGradient(64, 64, 0, 64, 64, 64);
  g.addColorStop(0, 'rgba(255,255,255,1)'); g.addColorStop(0.18, 'rgba(255,255,255,0.92)');
  g.addColorStop(0.42, 'rgba(255,255,255,0.35)'); g.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = g; x.fillRect(0, 0, 128, 128);
  // 十字星芒
  x.globalCompositeOperation = 'lighter'; x.strokeStyle = 'rgba(255,255,255,0.5)'; x.lineWidth = 1.2;
  x.beginPath(); x.moveTo(64, 12); x.lineTo(64, 116); x.moveTo(12, 64); x.lineTo(116, 64); x.stroke();
  const t = new THREE.CanvasTexture(c); t.needsUpdate = true; return t;
}
function softTexture() {
  const c = document.createElement('canvas'); c.width = c.height = 128;
  const x = c.getContext('2d'), g = x.createRadialGradient(64, 64, 0, 64, 64, 64);
  g.addColorStop(0, 'rgba(255,255,255,0.9)'); g.addColorStop(0.5, 'rgba(255,255,255,0.18)'); g.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = g; x.fillRect(0, 0, 128, 128);
  const t = new THREE.CanvasTexture(c); t.needsUpdate = true; return t;
}

// ---- 力导向布局(2D)+ 收束到半径 R,再散一点 z 做纵深 ----
function layout(nodes, edges) {
  const N = nodes.length, idx = {}; nodes.forEach((n, i) => idx[n.id] = i);
  nodes.forEach((n, i) => { const a = i * 2.3999; n.x = Math.cos(a) * (50 + i * 4); n.y = Math.sin(a) * (50 + i * 4); });
  const links = edges.map(e => [idx[e.s], idx[e.d]]).filter(l => l[0] != null && l[1] != null);
  const k = Math.sqrt((820 * 820) / Math.max(N, 20));
  for (let it = 0; it < 300; it++) {
    const cool = 1 - it / 300, fx = new Float64Array(N), fy = new Float64Array(N);
    for (let i = 0; i < N; i++) for (let j = i + 1; j < N; j++) {
      let dx = nodes[i].x - nodes[j].x, dy = nodes[i].y - nodes[j].y, d = Math.hypot(dx, dy) || 0.01, rep = k * k / d;
      const ux = dx / d, uy = dy / d; fx[i] += ux * rep; fy[i] += uy * rep; fx[j] -= ux * rep; fy[j] -= uy * rep;
    }
    for (const [a, b] of links) {
      let dx = nodes[a].x - nodes[b].x, dy = nodes[a].y - nodes[b].y, d = Math.hypot(dx, dy) || 0.01, att = d * d / k;
      const ux = dx / d, uy = dy / d; fx[a] -= ux * att; fy[a] -= uy * att; fx[b] += ux * att; fy[b] += uy * att;
    }
    const grav = N < 25 ? 0.05 : 0.03;
    for (let i = 0; i < N; i++) {
      fx[i] += -nodes[i].x * grav; fy[i] += -nodes[i].y * grav;
      const disp = Math.hypot(fx[i], fy[i]) || 0.01, lim = Math.min(disp, 16 * cool);
      nodes[i].x += fx[i] / disp * lim; nodes[i].y += fy[i] / disp * lim;
    }
  }
  let maxr = 1; nodes.forEach(n => maxr = Math.max(maxr, Math.hypot(n.x, n.y)));
  const s = 210 / maxr;
  nodes.forEach((n, i) => { n.x *= s; n.y *= s; n.z = Math.sin(i * 12.9898) * 55; });
}

function unmount() {
  if (!R) return;
  cancelAnimationFrame(R.raf);
  R.ro && R.ro.disconnect();
  R.dom.removeEventListener('pointermove', R.onMove);
  R.dom.removeEventListener('click', R.onClick);
  R.dom.removeEventListener('pointerleave', R.onLeave);
  try { R.renderer.dispose(); R.composer.dispose && R.composer.dispose(); } catch (e) {}
  R.scene.traverse(o => { if (o.geometry) o.geometry.dispose(); if (o.material) { const m = o.material; (Array.isArray(m) ? m : [m]).forEach(mm => { mm.map && mm.map.dispose(); mm.dispose(); }); } });
  if (R.canvas && R.canvas.parentNode) R.canvas.parentNode.removeChild(R.canvas);
  R = null;
}

function mount(container, data, cb) {
  cb = cb || {};
  // WebGL 支持性检测 → 不支持返回 false,调用方回退到 SVG
  try { const t = document.createElement('canvas'); if (!(t.getContext('webgl2') || t.getContext('webgl'))) return false; }
  catch (e) { return false; }
  unmount();

  const nodes = (data.nodes || []).slice(0, 600).map(n => ({ ...n }));
  if (!nodes.length) return false;
  const ids = new Set(nodes.map(n => n.id));
  const edges = (data.edges || []).filter(e => ids.has(e.s) && ids.has(e.d));
  layout(nodes, edges);
  const maxDeg = Math.max(1, ...nodes.map(n => n.deg || 0));

  const W = container.clientWidth || 800, H = container.clientHeight || 600;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(50, W / H, 1, 5000);
  camera.position.set(0, 46, 560); camera.lookAt(0, 0, 0);

  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(W, H); renderer.setClearColor(0x02040a, 1);
  const canvas = renderer.domElement;
  canvas.style.display = 'block'; canvas.style.width = '100%'; canvas.style.height = '100%'; canvas.style.borderRadius = '14px';
  container.appendChild(canvas);

  const group = new THREE.Group(); group.rotation.x = 0.14; scene.add(group);

  // 星云:几团大而暗的加色 sprite(indigo/violet/cyan)
  const soft = softTexture();
  const nebColors = [0x3b57c0, 0x7a4ac8, 0x1f6e9a, 0x8b5cf6];
  for (let i = 0; i < 7; i++) {
    const m = new THREE.SpriteMaterial({ map: soft, color: nebColors[i % nebColors.length], transparent: true, opacity: 0.10, blending: THREE.AdditiveBlending, depthWrite: false });
    const s = new THREE.Sprite(m); const a = i * 1.7;
    s.position.set(Math.cos(a) * 240, Math.sin(a) * 150, -260 - i * 40);
    const sc = 500 + i * 110; s.scale.set(sc, sc, 1); scene.add(s);
  }

  // 背景星场
  const bgN = 1600, bgPos = new Float32Array(bgN * 3);
  for (let i = 0; i < bgN; i++) {
    const r = 900 + Math.random() * 1600, th = Math.random() * Math.PI * 2, ph = Math.acos(2 * Math.random() - 1);
    bgPos[i * 3] = r * Math.sin(ph) * Math.cos(th); bgPos[i * 3 + 1] = r * Math.sin(ph) * Math.sin(th) * 0.5; bgPos[i * 3 + 2] = r * Math.cos(ph);
  }
  const bgGeo = new THREE.BufferGeometry(); bgGeo.setAttribute('position', new THREE.BufferAttribute(bgPos, 3));
  const bg = new THREE.Points(bgGeo, new THREE.PointsMaterial({ color: 0x9fb2e0, size: 2.2, sizeAttenuation: true, transparent: true, opacity: 0.55, depthWrite: false }));
  scene.add(bg);

  // 连线(星座)
  const linePos = new Float32Array(edges.length * 6), lineCol = new Float32Array(edges.length * 6);
  const pos = {}; nodes.forEach(n => pos[n.id] = n);
  const baseLine = new THREE.Color(0x93c5fd);
  edges.forEach((e, i) => {
    const a = pos[e.s], b = pos[e.d];
    linePos[i * 6] = a.x; linePos[i * 6 + 1] = a.y; linePos[i * 6 + 2] = a.z;
    linePos[i * 6 + 3] = b.x; linePos[i * 6 + 4] = b.y; linePos[i * 6 + 5] = b.z;
    for (let j = 0; j < 6; j++) lineCol[i * 6 + j] = baseLine.getHSL ? [baseLine.r, baseLine.g, baseLine.b][j % 3] : 0.5;
  });
  const lineGeo = new THREE.BufferGeometry();
  lineGeo.setAttribute('position', new THREE.BufferAttribute(linePos, 3));
  lineGeo.setAttribute('color', new THREE.BufferAttribute(lineCol, 3));
  const links = new THREE.LineSegments(lineGeo, new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.16, blending: THREE.AdditiveBlending, depthWrite: false }));
  group.add(links);

  // 节点(恒星 sprite)
  const starTex = starTexture();
  const sprites = [];
  nodes.forEach(n => {
    const col = new THREE.Color(KIND[n.kind] || KIND['?']);
    const mat = new THREE.SpriteMaterial({ map: starTex, color: col, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false });
    const sp = new THREE.Sprite(mat);
    const r = 14 + 26 * Math.sqrt((n.deg || 0) / maxDeg);
    sp.position.set(n.x, n.y, n.z); sp.scale.set(r, r, 1);
    sp.userData = { node: n, baseScale: r, doc: isDoc(n.id) };
    group.add(sp); sprites.push(sp);
  });

  // Bloom 后期
  const composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  const bloom = new UnrealBloomPass(new THREE.Vector2(W, H), 0.95, 0.55, 0.12);
  composer.addPass(bloom);
  composer.setSize(W, H);

  // 交互:raycast hover + click
  const ray = new THREE.Raycaster(); const ndc = new THREE.Vector2(); let hovered = null, lastXY = { x: 0, y: 0 };
  function pick(ev) {
    const rect = canvas.getBoundingClientRect();
    ndc.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
    ndc.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
    ray.setFromCamera(ndc, camera);
    const hit = ray.intersectObjects(sprites, false);
    return hit.length ? hit[0].object : null;
  }
  function setHover(sp) {
    if (hovered === sp) return;
    if (hovered) { const b = hovered.userData.baseScale; hovered.scale.set(b, b, 1); }
    hovered = sp;
    if (hovered) { const b = hovered.userData.baseScale * 1.35; hovered.scale.set(b, b, 1); }
    // 高亮相关连线
    const hid = hovered ? hovered.userData.node.id : null;
    const hi = new THREE.Color(0xffffff);
    edges.forEach((e, i) => {
      const on = hid && (e.s === hid || e.d === hid);
      const c = on ? hi : baseLine;
      for (let v = 0; v < 2; v++) { lineCol[i * 6 + v * 3] = c.r; lineCol[i * 6 + v * 3 + 1] = c.g; lineCol[i * 6 + v * 3 + 2] = c.b; }
    });
    lineGeo.attributes.color.needsUpdate = true;
    links.material.opacity = hid ? 0.5 : 0.16;
    canvas.style.cursor = (hovered && hovered.userData.doc) ? 'pointer' : 'default';
    cb.onHover && cb.onHover(hovered ? hovered.userData.node : null, lastXY.x, lastXY.y);
  }
  const onMove = (ev) => { lastXY = { x: ev.clientX, y: ev.clientY }; setHover(pick(ev)); if (hovered) cb.onHover && cb.onHover(hovered.userData.node, ev.clientX, ev.clientY); };
  const onLeave = () => setHover(null);
  const onClick = (ev) => { const sp = pick(ev); if (sp && sp.userData.doc && cb.onSelect) cb.onSelect(sp.userData.node.id); };
  canvas.addEventListener('pointermove', onMove);
  canvas.addEventListener('pointerleave', onLeave);
  canvas.addEventListener('click', onClick);

  const ro = new ResizeObserver(() => {
    const w = container.clientWidth || 1, h = container.clientHeight || 1;
    camera.aspect = w / h; camera.updateProjectionMatrix();
    renderer.setSize(w, h); composer.setSize(w, h);
  });
  ro.observe(container);

  let t0 = 0;
  function render(t) {
    R.raf = requestAnimationFrame(render);
    const dt = t - t0; t0 = t;
    group.rotation.y += 0.00016 * dt;      // 缓慢自转
    bg.rotation.y += 0.000006 * dt;
    sprites.forEach((sp, i) => {            // 轻微闪烁
      const tw = 1 + 0.06 * Math.sin(t * 0.001 + i * 1.7);
      const b = sp.userData.baseScale * (sp === hovered ? 1.35 : tw);
      sp.scale.set(b, b, 1);
    });
    composer.render();
  }
  R = { renderer, composer, scene, camera, canvas, dom: canvas, group, raf: 0, ro, onMove, onClick, onLeave };
  R.raf = requestAnimationFrame(render);
  return true;
}

window.__galaxy = { mount, unmount };
