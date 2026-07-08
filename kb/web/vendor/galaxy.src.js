// WebGL 知识星系 v2 —— "深邃干练"风(参考 3D ORBITAL KNOWLEDGE CORE):
// 深空黑底 + 轨道环 + 中心核 + 锐利衍射星芒 + 常显标签 + 拖拽旋转。three.js + UnrealBloom,打包成单文件。
// window.__galaxy = { mount(container, data, cb), unmount() };  cb = { onSelect(id), onHover(node|null, x, y) }
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';

const KIND = {
  Experience: '#e6ecff', Engineering: '#7fb0ff', Research: '#ff9e7a',
  Decision: '#ffd27a', Contract: '#7ff0d0', Person: '#c6a6ff', '?': '#8792ab',
};
const isDoc = (id) => /^(经验|工程转化|调研)\//.test(id);
let R;

// 一次性注入标签/提示样式
function ensureStyle() {
  if (document.getElementById('kbg-style')) return;
  const s = document.createElement('style'); s.id = 'kbg-style';
  s.textContent = `
    .kbg-labels{position:absolute;inset:0;overflow:hidden;pointer-events:none;z-index:2;}
    .kbg-lab{position:absolute;transform:translate(-50%,-50%);font:12px/1.3 "Inter",sans-serif;
      color:rgba(224,232,255,.92);text-shadow:0 1px 8px #000,0 0 3px #000;white-space:nowrap;
      pointer-events:auto;user-select:none;padding:1px 3px;transition:color .12s,opacity .2s;letter-spacing:.01em;}
    .kbg-lab.doc{cursor:pointer;} .kbg-lab.doc:hover{color:#fff;}
    .kbg-lab.core{color:rgba(150,168,214,.6);font:10px/1 "JetBrains Mono",ui-monospace,monospace;letter-spacing:.18em;}
    .kbg-hud{position:absolute;left:16px;top:14px;z-index:3;pointer-events:none;
      font:10.5px/1.5 "JetBrains Mono",ui-monospace,monospace;color:rgba(150,168,214,.65);letter-spacing:.08em;}
    .kbg-hud b{color:rgba(206,220,255,.85);font-weight:500;}
    .kbg-hud .dot{color:#34d399;}
    .kbg-hint{position:absolute;left:16px;bottom:12px;z-index:3;pointer-events:none;
      font:10px/1 "JetBrains Mono",ui-monospace,monospace;color:rgba(150,168,214,.4);letter-spacing:.1em;text-transform:uppercase;}`;
  document.head.appendChild(s);
}

// 锐利衍射恒星:亮而紧的核 + 长竖/短横星芒 + 微弱光晕(靠低 bloom 提亮,不糊成大球)
function starTexture() {
  const c = document.createElement('canvas'); c.width = c.height = 256; const x = c.getContext('2d');
  const halo = x.createRadialGradient(128, 128, 0, 128, 128, 96);
  halo.addColorStop(0, 'rgba(255,255,255,0.9)'); halo.addColorStop(0.12, 'rgba(255,255,255,0.5)');
  halo.addColorStop(0.35, 'rgba(255,255,255,0.10)'); halo.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = halo; x.fillRect(0, 0, 256, 256);
  x.globalCompositeOperation = 'lighter';
  const core = x.createRadialGradient(128, 128, 0, 128, 128, 20);
  core.addColorStop(0, 'rgba(255,255,255,1)'); core.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = core; x.fillRect(0, 0, 256, 256);
  const spike = (len, w) => {   // 一条中心亮、两端淡的锥形星芒(竖直);横向复用旋转
    const g = x.createLinearGradient(128, 128 - len, 128, 128 + len);
    g.addColorStop(0, 'rgba(255,255,255,0)'); g.addColorStop(0.5, 'rgba(255,255,255,0.85)'); g.addColorStop(1, 'rgba(255,255,255,0)');
    x.fillStyle = g; x.beginPath();
    x.moveTo(128, 128 - len); x.lineTo(128 + w, 128); x.lineTo(128, 128 + len); x.lineTo(128 - w, 128); x.closePath(); x.fill();
  };
  spike(120, 2.6);                                   // 竖芒(长)
  x.save(); x.translate(128, 128); x.rotate(Math.PI / 2); x.translate(-128, -128); spike(84, 2.2); x.restore();  // 横芒(短)
  const t = new THREE.CanvasTexture(c); t.needsUpdate = true; return t;
}
function softTexture() {
  const c = document.createElement('canvas'); c.width = c.height = 128; const x = c.getContext('2d');
  const g = x.createRadialGradient(64, 64, 0, 64, 64, 64);
  g.addColorStop(0, 'rgba(255,255,255,0.85)'); g.addColorStop(0.5, 'rgba(255,255,255,0.16)'); g.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = g; x.fillRect(0, 0, 128, 128);
  const t = new THREE.CanvasTexture(c); t.needsUpdate = true; return t;
}

// 轨道布局:核在中心,节点用向日葵式(黄金角 + 变半径)散布在外环带上,干净、不挤中心
function layout(nodes) {
  const N = nodes.length, R0 = 210, inner = 0.42, outer = 0.98;
  nodes.forEach((n, i) => {
    const t = N === 1 ? 0.5 : ((i * 0.618034) % 1);          // 变半径,均匀铺满环带
    const rad = R0 * (inner + (outer - inner) * t);
    const ang = i * 2.399963;                                 // 黄金角 → 角向均匀
    n.x = Math.cos(ang) * rad; n.y = Math.sin(ang) * rad; n.z = Math.sin(i * 4.1) * 22;
  });
  return R0;
}

function unmount() {
  if (!R) return;
  cancelAnimationFrame(R.raf); R.ro && R.ro.disconnect();
  window.removeEventListener('pointerup', R.onUp);
  const c = R.canvas;
  c.removeEventListener('pointerdown', R.onDown); c.removeEventListener('pointermove', R.onMove); c.removeEventListener('pointerleave', R.onLeave);
  try { R.renderer.dispose(); R.composer.dispose && R.composer.dispose(); } catch (e) {}
  R.scene.traverse(o => { if (o.geometry) o.geometry.dispose(); if (o.material) { const m = o.material; (Array.isArray(m) ? m : [m]).forEach(mm => { mm.map && mm.map.dispose(); mm.dispose(); }); } });
  if (R.labels && R.labels.parentNode) R.labels.parentNode.removeChild(R.labels);
  if (R.hud && R.hud.parentNode) R.hud.parentNode.removeChild(R.hud);
  if (R.hint && R.hint.parentNode) R.hint.parentNode.removeChild(R.hint);
  if (R.canvas && R.canvas.parentNode) R.canvas.parentNode.removeChild(R.canvas);
  R = null;
}

function mount(container, data, cb) {
  cb = cb || {};
  try { const t = document.createElement('canvas'); if (!(t.getContext('webgl2') || t.getContext('webgl'))) return false; }
  catch (e) { return false; }
  unmount(); ensureStyle();

  const nodes = (data.nodes || []).slice(0, 600).map(n => ({ ...n }));
  if (!nodes.length) return false;
  const ids = new Set(nodes.map(n => n.id));
  const edges = (data.edges || []).filter(e => ids.has(e.s) && ids.has(e.d));
  const R0 = layout(nodes);
  const maxDeg = Math.max(1, ...nodes.map(n => n.deg || 0));

  const W = container.clientWidth || 800, H = container.clientHeight || 600;
  if (getComputedStyle(container).position === 'static') container.style.position = 'relative';

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(48, W / H, 1, 6000);
  camera.position.set(0, 30, 560); camera.lookAt(0, 0, 0);

  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(W, H); renderer.setClearColor(0x01020a, 1);
  const canvas = renderer.domElement;
  canvas.style.display = 'block'; canvas.style.width = '100%'; canvas.style.height = '100%'; canvas.style.borderRadius = '14px'; canvas.style.cursor = 'grab';
  container.appendChild(canvas);

  const group = new THREE.Group(); group.rotation.x = 0.52; scene.add(group);   // 倾斜 → 轨道呈椭圆

  // 极暗星云(克制)+ 中心柔光
  const soft = softTexture();
  const neb = new THREE.Sprite(new THREE.SpriteMaterial({ map: soft, color: 0x2a3aa0, transparent: true, opacity: 0.07, blending: THREE.AdditiveBlending, depthWrite: false }));
  neb.position.set(0, 0, -120); neb.scale.set(720, 580, 1); scene.add(neb);
  const glow = new THREE.Sprite(new THREE.SpriteMaterial({ map: soft, color: 0x8b6cf0, transparent: true, opacity: 0.16, blending: THREE.AdditiveBlending, depthWrite: false }));
  glow.scale.set(165, 165, 1); group.add(glow);

  // 背景细星场(小而暗,深邃)
  const bgN = 1800, bgPos = new Float32Array(bgN * 3);
  for (let i = 0; i < bgN; i++) {
    const r = 1000 + Math.random() * 2000, th = Math.random() * Math.PI * 2, ph = Math.acos(2 * Math.random() - 1);
    bgPos[i * 3] = r * Math.sin(ph) * Math.cos(th); bgPos[i * 3 + 1] = r * Math.sin(ph) * Math.sin(th); bgPos[i * 3 + 2] = r * Math.cos(ph);
  }
  const bgGeo = new THREE.BufferGeometry(); bgGeo.setAttribute('position', new THREE.BufferAttribute(bgPos, 3));
  const bg = new THREE.Points(bgGeo, new THREE.PointsMaterial({ color: 0x8fa2d0, size: 1.7, sizeAttenuation: true, transparent: true, opacity: 0.5, depthWrite: false }));
  scene.add(bg);

  // 同心轨道环(细、淡)
  for (const rr of [0.5, 0.74, 1.0]) {
    const seg = 128, pts = new Float32Array((seg + 1) * 3);
    for (let i = 0; i <= seg; i++) { const a = (i / seg) * Math.PI * 2; pts[i * 3] = Math.cos(a) * R0 * rr; pts[i * 3 + 1] = Math.sin(a) * R0 * rr; pts[i * 3 + 2] = 0; }
    const g = new THREE.BufferGeometry(); g.setAttribute('position', new THREE.BufferAttribute(pts, 3));
    group.add(new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0x3f5488, transparent: true, opacity: 0.28, depthWrite: false })));
  }

  // 中心核:实心球 + 双倾斜环 + 竖直光轴
  const core = new THREE.Mesh(new THREE.SphereGeometry(7, 24, 24), new THREE.MeshBasicMaterial({ color: 0xeae2ff }));
  group.add(core);
  const ringMat = new THREE.MeshBasicMaterial({ color: 0x9a7bff, transparent: true, opacity: 0.6, blending: THREE.AdditiveBlending, depthWrite: false });
  const cr1 = new THREE.Mesh(new THREE.TorusGeometry(24, 0.5, 8, 80), ringMat); cr1.rotation.x = 1.1; group.add(cr1);
  const cr2 = new THREE.Mesh(new THREE.TorusGeometry(30, 0.5, 8, 80), ringMat.clone()); cr2.rotation.x = 1.1; cr2.rotation.y = 0.8; group.add(cr2);
  const axis = new THREE.Sprite(new THREE.SpriteMaterial({ map: soft, color: 0xb9a8ff, transparent: true, opacity: 0.3, blending: THREE.AdditiveBlending, depthWrite: false }));
  axis.scale.set(30, 150, 1); scene.add(axis);   // 世界竖直光轴

  // 连线(星座细丝)
  const pos = {}; nodes.forEach(n => pos[n.id] = n);
  const linePos = new Float32Array(edges.length * 6), lineCol = new Float32Array(edges.length * 6);
  const base = new THREE.Color(0x5fa9ff);
  edges.forEach((e, i) => { const a = pos[e.s], b = pos[e.d];
    linePos.set([a.x, a.y, a.z, b.x, b.y, b.z], i * 6);
    for (let v = 0; v < 2; v++) { lineCol[i * 6 + v * 3] = base.r; lineCol[i * 6 + v * 3 + 1] = base.g; lineCol[i * 6 + v * 3 + 2] = base.b; } });
  const lineGeo = new THREE.BufferGeometry();
  lineGeo.setAttribute('position', new THREE.BufferAttribute(linePos, 3));
  lineGeo.setAttribute('color', new THREE.BufferAttribute(lineCol, 3));
  const links = new THREE.LineSegments(lineGeo, new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.32, depthWrite: false }));
  group.add(links);

  // 节点(锐利恒星)
  const starTex = starTexture(); const sprites = [];
  nodes.forEach(n => {
    const col = new THREE.Color(KIND[n.kind] || KIND['?']);
    const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: starTex, color: col, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
    const r = 11 + 12 * Math.sqrt((n.deg || 0) / maxDeg);
    sp.position.set(n.x, n.y, n.z); sp.scale.set(r, r, 1);
    sp.userData = { node: n, baseScale: r, doc: isDoc(n.id) };
    group.add(sp); sprites.push(sp);
  });

  // Bloom(克制:提亮星芒,不糊成大球)
  const composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  const bloom = new UnrealBloomPass(new THREE.Vector2(W, H), 0.62, 0.32, 0.2);
  composer.addPass(bloom); composer.setSize(W, H);

  // 常显标签(DOM 覆盖层)
  const labels = document.createElement('div'); labels.className = 'kbg-labels'; container.appendChild(labels);
  sprites.forEach(sp => {
    const n = sp.userData.node, el = document.createElement('div');
    el.className = 'kbg-lab' + (sp.userData.doc ? ' doc' : '');
    el.textContent = n.title || n.id;
    if (sp.userData.doc) { el.onclick = (ev) => { ev.stopPropagation(); cb.onSelect && cb.onSelect(n.id); }; }
    el.onmouseenter = (ev) => cb.onHover && cb.onHover(n, ev.clientX, ev.clientY);
    el.onmousemove = (ev) => cb.onHover && cb.onHover(n, ev.clientX, ev.clientY);
    el.onmouseleave = () => cb.onHover && cb.onHover(null, 0, 0);
    labels.appendChild(el); sp.userData.label = el;
  });
  const coreLab = document.createElement('div'); coreLab.className = 'kbg-lab core'; coreLab.textContent = 'CORE'; labels.appendChild(coreLab);

  // HUD + 提示
  const hud = document.createElement('div'); hud.className = 'kbg-hud';
  hud.innerHTML = `<span class="dot">●</span> <b>知识星系</b> · KNOWLEDGE GALAXY<br>节点 ${nodes.length} · 关联 ${edges.length} · 3D WEBGL`;
  container.appendChild(hud);
  const hint = document.createElement('div'); hint.className = 'kbg-hint'; hint.textContent = '拖拽空白旋转 · 点击星点打开文档'; container.appendChild(hint);

  // 交互:hover / 点击 / 拖拽旋转
  const ray = new THREE.Raycaster(); const ndc = new THREE.Vector2(); let hovered = null;
  let dragging = false, dragMoved = false, downX = 0, downY = 0, lastX = 0, lastY = 0, autospin = true;
  function pick(ev) {
    const rect = canvas.getBoundingClientRect();
    ndc.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1; ndc.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
    ray.setFromCamera(ndc, camera); const hit = ray.intersectObjects(sprites, false); return hit.length ? hit[0].object : null;
  }
  function setHover(sp, ev) {
    if (hovered && hovered !== sp) { const b = hovered.userData.baseScale; hovered.scale.set(b, b, 1); }
    hovered = sp;
    const hid = sp ? sp.userData.node.id : null;
    edges.forEach((e, i) => { const on = hid && (e.s === hid || e.d === hid); const c = on ? new THREE.Color(0xffffff) : base;
      for (let v = 0; v < 2; v++) { lineCol[i * 6 + v * 3] = c.r; lineCol[i * 6 + v * 3 + 1] = c.g; lineCol[i * 6 + v * 3 + 2] = c.b; } });
    lineGeo.attributes.color.needsUpdate = true; links.material.opacity = hid ? 0.6 : 0.32;
    canvas.style.cursor = dragging ? 'grabbing' : (sp && sp.userData.doc ? 'pointer' : 'grab');
    cb.onHover && cb.onHover(sp ? sp.userData.node : null, ev ? ev.clientX : 0, ev ? ev.clientY : 0);
  }
  const onDown = (ev) => { dragging = true; dragMoved = false; downX = lastX = ev.clientX; downY = lastY = ev.clientY; autospin = false; canvas.style.cursor = 'grabbing'; };
  const onMove = (ev) => {
    if (dragging) {
      const dx = ev.clientX - lastX, dy = ev.clientY - lastY; lastX = ev.clientX; lastY = ev.clientY;
      if (Math.abs(ev.clientX - downX) + Math.abs(ev.clientY - downY) > 4) dragMoved = true;
      group.rotation.y += dx * 0.005; group.rotation.x = Math.max(0.1, Math.min(1.25, group.rotation.x + dy * 0.004));
    } else { setHover(pick(ev), ev); }
  };
  const onUp = (ev) => {
    if (dragging && !dragMoved) { const sp = pick(ev); if (sp && sp.userData.doc) cb.onSelect && cb.onSelect(sp.userData.node.id); }
    dragging = false; canvas.style.cursor = 'grab'; setTimeout(() => { autospin = true; }, 2500);
  };
  const onLeave = () => { if (!dragging) setHover(null, null); };
  canvas.addEventListener('pointerdown', onDown);
  canvas.addEventListener('pointermove', onMove);
  canvas.addEventListener('pointerleave', onLeave);
  window.addEventListener('pointerup', onUp);

  const ro = new ResizeObserver(() => { const w = container.clientWidth || 1, h = container.clientHeight || 1;
    camera.aspect = w / h; camera.updateProjectionMatrix(); renderer.setSize(w, h); composer.setSize(w, h); });
  ro.observe(container);

  const v = new THREE.Vector3();
  function projectLabel(el, worldObj, dy) {
    worldObj.getWorldPosition(v); v.project(camera);
    if (v.z > 1) { el.style.display = 'none'; return; }
    el.style.display = '';
    const rect = canvas.getBoundingClientRect();
    el.style.left = ((v.x * 0.5 + 0.5) * rect.width) + 'px';
    el.style.top = ((-v.y * 0.5 + 0.5) * rect.height + (dy || 0)) + 'px';
  }
  let t0 = 0;
  function render(t) {
    R.raf = requestAnimationFrame(render); const dt = Math.min(t - t0, 60); t0 = t;
    if (autospin && !dragging) group.rotation.y += 0.00007 * dt;
    bg.rotation.y += 0.000004 * dt; cr1.rotation.z += 0.0002 * dt; cr2.rotation.z -= 0.00015 * dt;
    sprites.forEach((sp, i) => { const tw = 1 + 0.05 * Math.sin(t * 0.001 + i * 1.7);
      const b = sp.userData.baseScale * (sp === hovered ? 1.4 : tw); sp.scale.set(b, b, 1);
      projectLabel(sp.userData.label, sp, -sp.userData.baseScale - 10); });
    projectLabel(coreLab, core, 20);
    composer.render();
  }
  R = { renderer, composer, scene, camera, canvas, group, raf: 0, ro, labels, hud, hint, onDown, onMove, onLeave, onUp };
  R.raf = requestAnimationFrame(render);
  return true;
}

window.__galaxy = { mount, unmount };
