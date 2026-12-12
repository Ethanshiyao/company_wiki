// WebGL 知识星系 v3 —— 忠实移植参考「3D ORBITAL KNOWLEDGE CORE」:
// 三层 = OGL 全屏星云/星场着色器(底) + three.js 轨道场景(核/环/衍射星/连线/行进脉冲,透明+Bloom) + 2D 覆盖标签层。
// window.__galaxy = { mount(container, data, cb), unmount(), focus(ids), peek(id) };  cb = { onSelect(id, kind), onHover(node|null,x,y) }
// 数据:nodes = [{id, kind:'Folder'|'Doc', title, summary, parent?, size?}],edges = [{s, d}]
// 顶层文件夹 = 大星,走主轨道;其下文档 = 小星,绕所属大星公转;根目录文档直接走主轨道。
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { Renderer, Program, Mesh, Color, Triangle } from 'ogl';

const glowColors = ['#ffd27a', '#7fb0ff', '#ff9e7a', '#7ff0d0', '#c6a6ff', '#f9a8d4', '#a3e635', '#38bdf8'];   // 每个文件夹一种色,文档随所属文件夹
let R;

// ---------- 纹理(逐行照搬参考) ----------
function createCircleTexture() {
  const c = document.createElement('canvas'); c.width = 16; c.height = 16; const ctx = c.getContext('2d');
  const g = ctx.createRadialGradient(8, 8, 0, 8, 8, 8);
  g.addColorStop(0, 'rgba(255,255,255,1)'); g.addColorStop(0.3, 'rgba(255,255,255,0.8)'); g.addColorStop(1, 'rgba(255,255,255,0)');
  ctx.fillStyle = g; ctx.fillRect(0, 0, 16, 16); return new THREE.CanvasTexture(c);
}
function createNebulaTexture(colorStr) {
  const c = document.createElement('canvas'); c.width = 128; c.height = 128; const ctx = c.getContext('2d');
  const g = ctx.createRadialGradient(64, 64, 0, 64, 64, 64);
  g.addColorStop(0, `${colorStr}2a`); g.addColorStop(0.25, `${colorStr}14`); g.addColorStop(0.55, `${colorStr}06`); g.addColorStop(0.8, `${colorStr}01`); g.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = g; ctx.fillRect(0, 0, 128, 128); return new THREE.CanvasTexture(c);
}
function createStellarTexture(colorStr) {
  const c = document.createElement('canvas'); c.width = 128; c.height = 128; const ctx = c.getContext('2d');
  const grad = ctx.createRadialGradient(64, 64, 0, 64, 64, 56);
  grad.addColorStop(0, 'rgba(255,255,255,1.0)'); grad.addColorStop(0.12, colorStr); grad.addColorStop(0.32, `${colorStr}2a`); grad.addColorStop(0.72, `${colorStr}04`); grad.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = grad; ctx.beginPath(); ctx.arc(64, 64, 64, 0, Math.PI * 2); ctx.fill();
  ctx.strokeStyle = `${colorStr}20`; ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(64, 64, 32, 0, Math.PI * 2); ctx.stroke();
  const drawNeedle = (len, width, angle) => {
    ctx.save(); ctx.translate(64, 64); ctx.rotate(angle);
    const ng = ctx.createLinearGradient(0, 0, len, 0);
    ng.addColorStop(0, '#ffffff'); ng.addColorStop(0.1, 'rgba(255,255,255,0.95)'); ng.addColorStop(0.5, `${colorStr}44`); ng.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = ng;
    ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(len * 0.05, width); ctx.lineTo(len, 0); ctx.lineTo(len * 0.05, -width); ctx.closePath(); ctx.fill();
    ctx.rotate(Math.PI);
    ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(len * 0.05, width); ctx.lineTo(len, 0); ctx.lineTo(len * 0.05, -width); ctx.closePath(); ctx.fill();
    ctx.restore();
  };
  drawNeedle(54, 1.8, Math.PI / 2); drawNeedle(38, 1.4, 0);
  ctx.strokeStyle = 'rgba(56,189,248,0.22)'; ctx.beginPath(); ctx.arc(63.5, 63.5, 12, 0, Math.PI * 2); ctx.stroke();
  ctx.strokeStyle = 'rgba(251,146,60,0.16)'; ctx.beginPath(); ctx.arc(64.5, 64.5, 12, 0, Math.PI * 2); ctx.stroke();
  ctx.fillStyle = '#ffffff'; ctx.beginPath(); ctx.arc(64, 64, 4.5, 0, Math.PI * 2); ctx.fill();
  return new THREE.CanvasTexture(c);
}

// ---------- OGL 全屏星云/星场背景(逐行照搬参考 Galaxy.tsx) ----------
const BG_VERT = `attribute vec2 uv;attribute vec2 position;varying vec2 vUv;void main(){vUv=uv;gl_Position=vec4(position,0,1);}`;
const BG_FRAG = `precision highp float;
uniform float uTime;uniform vec3 uResolution;uniform vec2 uFocal;uniform vec2 uRotation;uniform float uStarSpeed;uniform float uDensity;
uniform float uHueShift;uniform float uSpeed;uniform vec2 uMouse;uniform float uGlowIntensity;uniform float uSaturation;uniform bool uMouseRepulsion;
uniform float uTwinkleIntensity;uniform float uRotationSpeed;uniform float uRepulsionStrength;uniform float uMouseActiveFactor;uniform float uAutoCenterRepulsion;uniform bool uTransparent;
varying vec2 vUv;
#define NUM_LAYER 4.0
#define STAR_COLOR_CUTOFF 0.15
#define MAT45 mat2(0.7071,-0.7071,0.7071,0.7071)
#define PERIOD 4.0
float Hash21(vec2 p){p=fract(p*vec2(123.34,456.21));p+=dot(p,p+45.32);return fract(p.x*p.y);}
float tri(float x){return abs(fract(x)*2.0-1.0);}
float tris(float x){float t=fract(x);return 1.0-smoothstep(0.0,1.0,abs(2.0*t-1.0));}
float trisn(float x){float t=fract(x);return 2.0*(1.0-smoothstep(0.0,1.0,abs(2.0*t-1.0)))-1.0;}
vec3 hsv2rgb(vec3 c){vec4 K=vec4(1.0,2.0/3.0,1.0/3.0,3.0);vec3 p=abs(fract(c.xxx+K.xyz)*6.0-K.www);return c.z*mix(K.xxx,clamp(p-K.xxx,0.0,1.0),c.y);}
float noise(in vec2 p){vec2 i=floor(p);vec2 f=fract(p);vec2 u=f*f*(3.0-2.0*f);return mix(mix(Hash21(i+vec2(0.0,0.0)),Hash21(i+vec2(1.0,0.0)),u.x),mix(Hash21(i+vec2(0.0,1.0)),Hash21(i+vec2(1.0,1.0)),u.x),u.y);}
float fbm(in vec2 p){float v=0.0;float a=0.5;vec2 shift=vec2(100.0);mat2 rot=mat2(0.87758,0.47942,-0.47942,0.87758);for(int i=0;i<4;++i){v+=a*noise(p);p=rot*p*2.0+shift;a*=0.5;}return v;}
float Star(vec2 uv,float flare){float d=length(uv);float m=(0.012*uGlowIntensity)/d;float rays=smoothstep(0.0,1.0,1.0-abs(uv.x*uv.y*3000.0));m+=rays*flare*uGlowIntensity*0.12;uv*=MAT45;rays=smoothstep(0.0,1.0,1.0-abs(uv.x*uv.y*3000.0));m+=rays*0.06*flare*uGlowIntensity;m+=exp(-d*24.0)*uGlowIntensity*0.25;m*=smoothstep(1.0,0.1,d);return m;}
vec3 StarLayer(vec2 uv){vec3 col=vec3(0.0);vec2 gv=fract(uv)-0.5;vec2 id=floor(uv);
for(int y=-1;y<=1;y++){for(int x=-1;x<=1;x++){vec2 offset=vec2(float(x),float(y));vec2 si=id+vec2(float(x),float(y));float seed=Hash21(si);float size=fract(seed*345.32);float glossLocal=tri(uStarSpeed/(PERIOD*seed+1.0));float flareSize=smoothstep(0.95,1.0,size)*glossLocal;
float red=smoothstep(STAR_COLOR_CUTOFF,1.0,Hash21(si+1.0))+STAR_COLOR_CUTOFF;float blu=smoothstep(STAR_COLOR_CUTOFF,1.0,Hash21(si+3.0))+STAR_COLOR_CUTOFF;float grn=min(red,blu)*seed;vec3 base=vec3(red,grn,blu);
float hue=atan(base.g-base.r,base.b-base.r)/(2.0*3.14159)+0.5;hue=fract(hue+uHueShift/360.0);float sat=length(base-vec3(dot(base,vec3(0.299,0.587,0.114))))*mix(0.4,1.0,uSaturation);float val=max(max(base.r,base.g),base.b);base=hsv2rgb(vec3(hue,sat*1.3,val*0.95));
vec2 pad=vec2(tris(seed*34.0+uTime*uSpeed/12.0),tris(seed*38.0+uTime*uSpeed/32.0))-0.5;float star=Star(gv-offset-pad,flareSize);vec3 color=base;float twinkle=trisn(uTime*uSpeed*0.6+seed*6.2831)*0.4+1.0;twinkle=mix(1.0,twinkle,uTwinkleIntensity);star*=twinkle;col+=star*size*color*1.1;}}return col;}
void main(){vec2 focalPx=uFocal*uResolution.xy;vec2 uv=(vUv*uResolution.xy-focalPx)/uResolution.y;vec2 mouseNorm=uMouse-vec2(0.5);
if(uAutoCenterRepulsion>0.0){vec2 centerUV=vec2(0.0,0.0);float centerDist=length(uv-centerUV);vec2 repulsion=normalize(uv-centerUV)*(uAutoCenterRepulsion/(centerDist+0.1));uv+=repulsion*0.05;}else if(uMouseRepulsion){vec2 mousePosUV=(uMouse*uResolution.xy-focalPx)/uResolution.y;float mouseDist=length(uv-mousePosUV);vec2 repulsion=normalize(uv-mousePosUV)*(uRepulsionStrength/(mouseDist+0.1));uv+=repulsion*0.05*uMouseActiveFactor;}else{vec2 mouseOffset=mouseNorm*0.1*uMouseActiveFactor;uv+=mouseOffset;}
float autoRotAngle=uTime*uRotationSpeed;mat2 autoRot=mat2(cos(autoRotAngle),-sin(autoRotAngle),sin(autoRotAngle),cos(autoRotAngle));uv=autoRot*uv;uv=mat2(uRotation.x,-uRotation.y,uRotation.y,uRotation.x)*uv;
vec2 nebulaUV=uv*1.4;float timeOffset=uTime*0.02;float n1=fbm(nebulaUV+vec2(timeOffset,-timeOffset*0.5));float n2=fbm(nebulaUV*1.7-vec2(-timeOffset*0.4,timeOffset*0.7));
vec3 colorTeal=vec3(0.01,0.08,0.18);vec3 colorPurple=vec3(0.07,0.03,0.15);vec3 colorCyan=vec3(0.02,0.14,0.22);vec3 colorPink=vec3(0.18,0.02,0.12);
vec3 nebula=colorTeal;nebula=mix(nebula,colorPurple,smoothstep(0.2,0.8,n1));nebula=mix(nebula,colorCyan,smoothstep(0.3,0.9,n2*1.1)*0.7);nebula=mix(nebula,colorPink,smoothstep(0.45,0.95,(n1+n2)*0.5)*0.5);
float dustLane=fbm(nebulaUV*2.5+vec2(timeOffset*1.5));nebula=mix(nebula,vec3(0.002,0.001,0.003),smoothstep(0.7,0.95,dustLane)*0.65);
float dToCore=length(uv);float galacticGlow=exp(-dToCore*1.8)*0.15;nebula+=vec3(0.9,0.85,1.0)*galacticGlow;vec3 col=nebula;
for(float i=0.0;i<1.0;i+=1.0/NUM_LAYER){float depth=fract(i+uStarSpeed*uSpeed);float scale=mix(28.0*uDensity,1.2*uDensity,depth);float fade=depth*smoothstep(1.0,0.85,depth);col+=StarLayer(uv*scale+i*453.32)*fade;}
if(uTransparent){float alpha=length(col);alpha=smoothstep(0.0,0.2,alpha);alpha=min(alpha,1.0);gl_FragColor=vec4(col,alpha);}else{gl_FragColor=vec4(col,1.0);}}`;

function makeBackground(container) {
  const renderer = new Renderer({ alpha: false, premultipliedAlpha: false });
  const gl = renderer.gl; gl.clearColor(0, 0, 0, 1);
  const cvs = gl.canvas;
  cvs.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;z-index:0;border-radius:14px;';
  container.appendChild(cvs);
  const geometry = new Triangle(gl);
  const program = new Program(gl, {
    vertex: BG_VERT, fragment: BG_FRAG,
    uniforms: {
      uTime: { value: 0 }, uResolution: { value: new Color(gl.canvas.width, gl.canvas.height, gl.canvas.width / gl.canvas.height) },
      uFocal: { value: new Float32Array([0.5, 0.5]) }, uRotation: { value: new Float32Array([1.0, 0.0]) },
      uStarSpeed: { value: 0.5 }, uDensity: { value: 1.5 }, uHueShift: { value: 240 }, uSpeed: { value: 1.0 },
      uMouse: { value: new Float32Array([0.5, 0.5]) }, uGlowIntensity: { value: 0.65 }, uSaturation: { value: 0.8 },
      uMouseRepulsion: { value: true }, uTwinkleIntensity: { value: 0.3 }, uRotationSpeed: { value: 0.1 },
      uRepulsionStrength: { value: 2 }, uMouseActiveFactor: { value: 0.0 }, uAutoCenterRepulsion: { value: 0 }, uTransparent: { value: false },
    },
  });
  const mesh = new Mesh(gl, { geometry, program });
  const sm = { x: 0.5, y: 0.5 }, tm = { x: 0.5, y: 0.5 }; let ta = 0, sa = 0;
  function resize() { renderer.setSize(container.clientWidth, container.clientHeight);
    program.uniforms.uResolution.value = new Color(gl.canvas.width, gl.canvas.height, gl.canvas.width / gl.canvas.height); }
  resize();
  return {
    canvas: cvs, resize,
    setMouse(x, y) { tm.x = x; tm.y = y; ta = 1; },
    clearMouse() { ta = 0; },
    frame(t) {
      program.uniforms.uTime.value = t * 0.001; program.uniforms.uStarSpeed.value = (t * 0.001 * 0.5) / 10.0;
      sm.x += (tm.x - sm.x) * 0.05; sm.y += (tm.y - sm.y) * 0.05; sa += (ta - sa) * 0.05;
      program.uniforms.uMouse.value[0] = sm.x; program.uniforms.uMouse.value[1] = sm.y; program.uniforms.uMouseActiveFactor.value = sa;
      renderer.render({ scene: mesh });
    },
    destroy() { try { gl.getExtension('WEBGL_lose_context')?.loseContext(); } catch (e) {} if (cvs.parentNode) cvs.parentNode.removeChild(cvs); },
  };
}

function bhRingTexture() {
  const c = document.createElement('canvas'); c.width = c.height = 256; const x = c.getContext('2d');
  const g = x.createRadialGradient(128, 128, 0, 128, 128, 128);
  g.addColorStop(0, 'rgba(0,0,0,0)'); g.addColorStop(0.30, 'rgba(0,0,0,0)');
  g.addColorStop(0.40, 'rgba(255,246,230,0.06)'); g.addColorStop(0.46, 'rgba(255,240,214,0.85)');
  g.addColorStop(0.50, 'rgba(255,255,255,1)'); g.addColorStop(0.55, 'rgba(255,236,206,0.9)');
  g.addColorStop(0.63, 'rgba(190,214,255,0.18)'); g.addColorStop(0.8, 'rgba(160,190,255,0.03)'); g.addColorStop(1, 'rgba(0,0,0,0)');
  x.fillStyle = g; x.fillRect(0, 0, 256, 256); return new THREE.CanvasTexture(c);
}

function unmount() {
  if (!R) return;
  cancelAnimationFrame(R.raf); R.ro && R.ro.disconnect();
  R.c3d.removeEventListener('mousemove', R.onMove); R.c3d.removeEventListener('mousedown', R.onDown);
  window.removeEventListener('mouseup', R.onUp); R.c3d.removeEventListener('mouseleave', R.onLeave); R.c3d.removeEventListener('wheel', R.onWheel);
  try { R.renderer.dispose(); R.composer.dispose && R.composer.dispose(); } catch (e) {}
  try { R.bg.destroy(); } catch (e) {}
  R.scene && R.scene.traverse(o => { if (o.geometry) o.geometry.dispose(); if (o.material) { const m = o.material; (Array.isArray(m) ? m : [m]).forEach(mm => { mm.map && mm.map.dispose(); mm.dispose(); }); } });
  [R.c3d, R.overlay, R.hud, R.hint].forEach(el => { if (el && el.parentNode) el.parentNode.removeChild(el); });
  R = null;
}

function mount(container, data, cb) {
  cb = cb || {};
  try { const t = document.createElement('canvas'); if (!(t.getContext('webgl2') || t.getContext('webgl'))) return false; } catch (e) { return false; }
  unmount();
  const rawNodes = (data.nodes || []).slice(0, 400);
  if (!rawNodes.length) return false;
  const ids = new Set(rawNodes.map(n => n.id));
  const edges = (data.edges || []).filter(e => ids.has(e.s) && ids.has(e.d));
  const N = rawNodes.length;

  if (getComputedStyle(container).position === 'static') container.style.position = 'relative';

  // 节点 → 轨道模型:主星(文件夹 / 根目录文档)走 3 条主轨道;卫星(文件夹里的文档)绕主星转
  const ids0 = new Set(rawNodes.map(d => d.id));
  const primaries = rawNodes.filter(d => !(d.parent && ids0.has(d.parent)));
  const color = {}; primaries.filter(d => d.kind === 'Folder').forEach((d, i) => { color[d.id] = glowColors[i % glowColors.length]; });
  const satIdx = {};
  const nodes = rawNodes.map((d, idx) => {
    const base = { id: d.id, title: d.title || d.id, summary: d.summary || '', kind: d.kind, doc: d.kind === 'Doc', vx: 0, vy: 0, vz: 0 };
    const pi = primaries.indexOf(d);
    if (pi >= 0) {
      const orbitIndex = (pi % 3) + 1, orbitRadius = 110 + orbitIndex * 65;
      const angle = (pi * 2 * Math.PI) / primaries.length + (Math.random() - 0.5) * 0.4;
      const big = d.kind === 'Folder';
      return Object.assign(base, {
        angle, orbitRadius, orbitSpeed: 0.0004 + 0.0006 / orbitRadius,
        x: Math.cos(angle) * orbitRadius, y: 0, z: Math.sin(angle) * orbitRadius,
        radius: big ? 17 + Math.min((d.size || 0) * 1.4, 13) : 8,
        glowColor: big ? color[d.id] : '#cfe0ff',
      });
    }
    const k = satIdx[d.parent] = (satIdx[d.parent] || 0) + 1;   // 第 k 颗卫星:半径分层错开,免得挤在一圈
    return Object.assign(base, {
      parent: d.parent, angle: k * 2.39996, orbitRadius: 0, localR: 30 + (k % 4) * 9 + Math.floor(k / 4) * 3,
      orbitSpeed: 0.004 + 0.003 / (1 + (k % 4)), tilt: 0.25 + (k % 3) * 0.12,
      x: 0, y: 0, z: 0, radius: 5.5, glowColor: color[d.parent] || '#cfe0ff',
    });
  });
  const byId = {}; nodes.forEach(n => byId[n.id] = n);
  const conns = {}; nodes.forEach(n => conns[n.id] = []);
  edges.forEach(e => { if (conns[e.s]) conns[e.s].push(e.d); });

  let width = container.clientWidth || 800, height = container.clientHeight || 600;

  // --- 层 0:OGL 背景 ---
  const bg = makeBackground(container);

  // --- 层 10:three.js 3D 画布 ---
  const c3d = document.createElement('canvas');
  c3d.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;z-index:10;background:transparent;cursor:grab;border-radius:14px;';
  container.appendChild(c3d);

  // --- 层 20:2D 覆盖(标签/CORE/波纹) ---
  const overlay = document.createElement('canvas');
  overlay.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;z-index:20;pointer-events:none;';
  container.appendChild(overlay);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, width / height, 1, 3000);
  camera.position.set(0, 360, 680); camera.lookAt(0, -20, 0);
  const renderer = new THREE.WebGLRenderer({ canvas: c3d, antialias: true, alpha: true, powerPreference: 'high-performance' });
  renderer.setSize(width, height); renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2)); renderer.setClearColor(0x000000, 0);
  const composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  composer.addPass(new UnrealBloomPass(new THREE.Vector2(width, height), 1.15, 0.42, 0.28));

  const galaxyGroup = new THREE.Group(); scene.add(galaxyGroup);

  // 背景星场 3800(螺旋臂 + 闪烁 shader)
  const starCount = 3800, sp = new Float32Array(starCount * 3), sc = new Float32Array(starCount * 3), ss = new Float32Array(starCount), sph = new Float32Array(starCount);
  for (let i = 0; i < starCount; i++) {
    const r = 150 + Math.pow(Math.random(), 1.5) * 620; let a = Math.random() * Math.PI * 2;
    if (Math.random() < 0.7) { const arm = Math.random() < 0.5 ? 0 : 1; a = r * 0.0055 + arm * Math.PI + (Math.random() - 0.5) * 0.35; }
    sp[i * 3] = Math.cos(a) * r; sp[i * 3 + 2] = Math.sin(a) * r; sp[i * 3 + 1] = (Math.random() - 0.5) * (120 * Math.max(0, 1 - r / 770)) + (Math.random() - 0.5) * 15;
    ss[i] = 0.6 + Math.random() * 2.4; sph[i] = Math.random() * Math.PI * 2;
    const col = new THREE.Color(); const rr = Math.random();
    if (rr < 0.22) col.setHSL(0.58 + Math.random() * 0.05, 0.8, 0.82);
    else if (rr < 0.38) col.setHSL(0.06 + Math.random() * 0.04, 0.9, 0.72);
    else if (rr < 0.5) col.setHSL(0.12 + Math.random() * 0.03, 0.75, 0.8);
    else col.setRGB(1, 1, 1);
    sc[i * 3] = col.r; sc[i * 3 + 1] = col.g; sc[i * 3 + 2] = col.b;
  }
  const starGeo = new THREE.BufferGeometry();
  starGeo.setAttribute('position', new THREE.BufferAttribute(sp, 3)); starGeo.setAttribute('color', new THREE.BufferAttribute(sc, 3));
  starGeo.setAttribute('aSize', new THREE.BufferAttribute(ss, 1)); starGeo.setAttribute('aPhase', new THREE.BufferAttribute(sph, 1));
  const starMat = new THREE.ShaderMaterial({
    uniforms: { uTime: { value: 0 }, uTexture: { value: createCircleTexture() } },
    vertexShader: `uniform float uTime;attribute float aSize;attribute float aPhase;varying vec3 vColor;varying float vTwinkle;void main(){vColor=color;vTwinkle=sin(uTime*1.6+aPhase)*0.35+0.65;vec4 mv=modelViewMatrix*vec4(position,1.0);gl_Position=projectionMatrix*mv;gl_PointSize=aSize*(300.0/-mv.z);}`,
    fragmentShader: `uniform sampler2D uTexture;varying vec3 vColor;varying float vTwinkle;void main(){vec4 t=texture2D(uTexture,gl_PointCoord);gl_FragColor=vec4(vColor*vTwinkle,t.a*vTwinkle);}`,
    transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, vertexColors: true,
  });
  const starfield = new THREE.Points(starGeo, starMat); galaxyGroup.add(starfield);

  // 体积星云 15
  const nebGroup = new THREE.Group();
  const nebCols = ['#4f46e5', '#06b6d4', '#8b5cf6', '#3b82f6', '#1d4ed8'];
  const nebTex = nebCols.map(createNebulaTexture);
  for (let i = 0; i < 15; i++) {
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: nebTex[i % nebTex.length], transparent: true, opacity: 0.04, blending: THREE.AdditiveBlending, depthWrite: false }));
    const r = Math.pow(Math.random(), 1.6) * 580; let a = Math.random() * Math.PI * 2;
    if (Math.random() < 0.8) { const arm = Math.random() < 0.5 ? 0 : 1; a = r * 0.0055 + arm * Math.PI + (Math.random() - 0.5) * 0.5; }
    s.position.set(Math.cos(a) * r, (Math.random() - 0.5) * (60 * (1 - r / 650)) + (Math.random() - 0.5) * 10, Math.sin(a) * r);
    const sz = 100 + Math.random() * 120; s.scale.set(sz, sz, 1); s.userData = { r, angle: a, rotSpeed: 0.00004 + Math.random() * 0.00003 };
    nebGroup.add(s);
  }
  galaxyGroup.add(nebGroup);

  // 同心轨道环 3
  for (let i = 1; i <= 3; i++) {
    const radius = 110 + i * 65, seg = 128, pts = [];
    for (let j = 0; j <= seg; j++) { const th = (j / seg) * Math.PI * 2; pts.push(Math.cos(th) * radius, 0, Math.sin(th) * radius); }
    const g = new THREE.BufferGeometry(); g.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
    galaxyGroup.add(new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.08, blending: THREE.AdditiveBlending })));
  }

  // --- 中心黑洞(参考黑洞图:暗核 + 发光光子环 + 倾斜吸积盘)---
  // 事件视界:纯黑球,遮挡背后星光 → 真正的"暗核"(不叠任何发光在中心之上,保持全黑)
  const horizon = new THREE.Mesh(new THREE.SphereGeometry(8, 48, 48), new THREE.MeshBasicMaterial({ color: 0x000000 }));
  horizon.renderOrder = 5; galaxyGroup.add(horizon);
  // 吸积盘:程序化着色器 —— 层层流动的同心亮带 + 缠绕旋臂丝流 + doppler 增亮 + 暖冷渐变(参考 Interstellar 的密集环)
  const diskMat = new THREE.ShaderMaterial({
    uniforms: { uTime: { value: 0 } }, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide,
    vertexShader: `varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.0); }`,
    fragmentShader: `varying vec2 vUv; uniform float uTime;
      float h(vec2 p){p=fract(p*vec2(123.34,456.21));p+=dot(p,p+45.32);return fract(p.x*p.y);}
      float nz(vec2 p){vec2 i=floor(p),f=fract(p);vec2 u=f*f*(3.-2.*f);return mix(mix(h(i),h(i+vec2(1.,0.)),u.x),mix(h(i+vec2(0.,1.)),h(i+vec2(1.,1.)),u.x),u.y);}
      float fbm(vec2 p){float v=0.,a=.5;for(int i=0;i<6;i++){v+=a*nz(p);p*=2.03;a*=.55;}return v;}
      void main(){
        vec2 c=(vUv-0.5)*2.0; float r=length(c); float ang=atan(c.y,c.x);
        float radial=smoothstep(0.16,0.30,r)*smoothstep(1.0,0.42,r);
        if(radial<=0.001) discard;
        float wind=ang*2.0 + 7.0/max(r,0.18) - uTime*0.5;          // 缠绕旋臂(内快外慢)
        float warp=fbm(vec2(wind, r*2.5));                          // 仅用于相位,让亮带有机流动
        float flow=0.62+0.38*sin(r*24.0 - uTime*1.8 + warp*3.5);   // 平缓的流动亮带(0.24~1.0,绝不到 0 → 盘连续不破洞)
        float dens=radial*flow;
        float beam=pow(clamp(cos(ang+0.6)*0.5+0.5,0.0,1.0),1.8);   // 相对论 doppler:一侧亮一侧暗(柔和过渡)
        float bright=max(dens*mix(0.6,0.9,beam),0.0);              // doppler 收窄为微弱提示(0.6~0.9),整环亮度均匀,亮侧不再裁剪爆白
        vec3 hot=vec3(1.0,0.95,0.88), mid=vec3(1.0,0.68,0.32), cold=vec3(0.85,0.34,0.13);  // 温度:内热白→橙→外冷红
        vec3 col=mix(mix(hot,mid,smoothstep(0.28,0.55,r)),cold,smoothstep(0.55,1.0,r));
        col=mix(col, vec3(0.82,0.9,1.0), beam*0.3);                // 蓝移:接近侧微偏蓝白
        gl_FragColor=vec4(min(col*bright*0.95, vec3(0.82)), bright*0.9);   // HDR 上限:任何参数漂移都不会再裁剪成白块
      }`,
  });
  const ringGeo = new THREE.RingGeometry(8.5, 42, 240, 10);
  const disk = new THREE.Mesh(ringGeo, diskMat);          // 单层吸积盘:近边缘视角,横向铺开(去掉原来的第二层盘,避免"两个光环")
  disk.rotation.x = 1.4; disk.renderOrder = 2; galaxyGroup.add(disk);
  // 光子环:面向相机的亮环,围住暗核(黑洞的标志性亮圈)
  const photon = new THREE.Sprite(new THREE.SpriteMaterial({ map: bhRingTexture(), color: 0x7a6e5c, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));   // 调暗:叠在盘亮侧上不再冲成白团(复合峰值~1.1)
  photon.scale.set(30, 30, 1); photon.renderOrder = 4; galaxyGroup.add(photon);

  // 节点星 sprites
  const nodeGroup = new THREE.Group(); galaxyGroup.add(nodeGroup);
  const spritesMap = {}, texCache = {};
  nodes.forEach(n => {
    if (!texCache[n.glowColor]) texCache[n.glowColor] = createStellarTexture(n.glowColor);
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: texCache[n.glowColor], transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
    s.scale.set(n.radius * 1.6, n.radius * 1.6, 1); s.userData = { nodeId: n.id }; nodeGroup.add(s); spritesMap[n.id] = s;
  });

  // 连线 + 行进脉冲
  const linksGeo = new THREE.BufferGeometry();
  const linksMesh = new THREE.LineSegments(linksGeo, new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.3, blending: THREE.AdditiveBlending }));
  galaxyGroup.add(linksMesh);
  const pulses = []; const pulseGeo = new THREE.BufferGeometry();
  const pulsePoints = new THREE.Points(pulseGeo, new THREE.PointsMaterial({ size: 7.5, color: 0xfbbf24, transparent: true, opacity: 0.95, map: createCircleTexture(), blending: THREE.AdditiveBlending, depthWrite: false }));
  galaxyGroup.add(pulsePoints);

  // HUD + 提示
  const hud = document.createElement('div');
  hud.style.cssText = 'position:absolute;top:14px;left:16px;z-index:30;pointer-events:none;display:flex;flex-direction:column;gap:2px;';
  hud.innerHTML = `<div style="display:flex;align-items:center;gap:8px"><span style="width:7px;height:7px;border-radius:50%;background:#34d399;box-shadow:0 0 6px #34d399"></span><span style="font:10px/1 'JetBrains Mono',ui-monospace,monospace;letter-spacing:.12em;color:#cbd5e1;text-transform:uppercase">3D ORBITAL KNOWLEDGE CORE v2.0</span></div><div style="font:9px/1.4 'JetBrains Mono',ui-monospace,monospace;color:#64748b">NODES: ${N} | FILAMENTS: ${edges.length} | PERSPECTIVE: 3D WEBGL</div>`;
  container.appendChild(hud);
  const hint = document.createElement('div');
  hint.style.cssText = "position:absolute;bottom:12px;left:16px;z-index:30;pointer-events:none;font:9px/1 'JetBrains Mono',ui-monospace,monospace;letter-spacing:.1em;color:#64748b;text-transform:uppercase;";
  hint.textContent = 'DRAG SPACE TO ROTATE GALAXY | DRAG STAR TO SHIFT ORBIT | SCROLL TO ZOOM';
  container.appendChild(hint);

  const octx = overlay.getContext('2d');
  function resize() {
    width = container.clientWidth || 1; height = container.clientHeight || 1;
    renderer.setSize(width, height); composer.setSize(width, height); camera.aspect = width / height; camera.updateProjectionMatrix();
    const dpr = window.devicePixelRatio || 1;
    overlay.width = width * dpr; overlay.height = height * dpr; overlay.style.width = width + 'px'; overlay.style.height = height + 'px'; octx.setTransform(dpr, 0, 0, dpr, 0, 0);
    bg.resize();
  }
  const ro = new ResizeObserver(resize); ro.observe(container); resize();

  // 交互
  const mouse = { x: 0, y: 0 }, prev = { x: 0, y: 0 };
  let orbiting = false, dragId = null, downId = null;
  const target = { x: 0.45, y: -0.15 }, cur = { x: 0.45, y: -0.15 };
  const raycaster = new THREE.Raycaster(), nm = new THREE.Vector2(), tmp = new THREE.Vector3();
  function hitTest(px, py) {
    const rect = c3d.getBoundingClientRect(); nm.x = (px / rect.width) * 2 - 1; nm.y = -(py / rect.height) * 2 + 1;
    raycaster.setFromCamera(nm, camera); let hit = null, min = Infinity;
    for (const n of nodes) { tmp.set(n.x, n.y, n.z).applyMatrix4(galaxyGroup.matrixWorld);
      if (raycaster.ray.distanceToPoint(tmp) < n.radius * 1.5) { const dc = raycaster.ray.origin.distanceTo(tmp); if (dc < min) { min = dc; hit = n; } } }
    return hit;
  }
  const onMove = (e) => {
    const rect = c3d.getBoundingClientRect(); const x = e.clientX - rect.left, y = e.clientY - rect.top; mouse.x = x; mouse.y = y;
    bg.setMouse(x / rect.width, 1 - y / rect.height);
    if (dragId) return;
    if (orbiting) { target.y += (x - prev.x) * 0.005; target.x = Math.max(-0.15, Math.min(1.2, target.x + (y - prev.y) * 0.005)); prev.x = x; prev.y = y; c3d.style.cursor = 'grabbing'; return; }
    const hit = hitTest(x, y); R.hoverId = hit ? hit.id : null;
    c3d.style.cursor = hit ? 'pointer' : 'grab';
    cb.onHover && cb.onHover(hit || null, e.clientX, e.clientY);
  };
  const onDown = (e) => {
    const rect = c3d.getBoundingClientRect(); const x = e.clientX - rect.left, y = e.clientY - rect.top; mouse.x = x; mouse.y = y; prev.x = x; prev.y = y;
    const hit = hitTest(x, y); if (hit) { downId = hit.id; if (!hit.parent) dragId = hit.id; R.hoverId = null; cb.onHover && cb.onHover(null, 0, 0); } else { orbiting = true; }
  };
  const onUp = () => { if (downId) { const n = byId[downId]; if (n) cb.onSelect && cb.onSelect(downId, n.kind); downId = dragId = null; } orbiting = false; c3d.style.cursor = 'grab'; };
  const onLeave = () => { dragId = downId = null; orbiting = false; R.hoverId = null; bg.clearMouse(); cb.onHover && cb.onHover(null, 0, 0); };
  const camTarget = new THREE.Vector3(0, -20, 0), camDir = camera.position.clone().sub(camTarget).normalize();
  let camDist = camera.position.distanceTo(camTarget);
  const onWheel = (e) => {
    e.preventDefault();
    camDist = Math.max(120, Math.min(1600, camDist * Math.exp(e.deltaY * 0.0015)));
    camera.position.copy(camTarget).addScaledVector(camDir, camDist); camera.lookAt(camTarget);
  };
  c3d.addEventListener('wheel', onWheel, { passive: false });
  c3d.addEventListener('mousemove', onMove); c3d.addEventListener('mousedown', onDown); c3d.addEventListener('mouseleave', onLeave); window.addEventListener('mouseup', onUp);

  function render() {
    R.raf = requestAnimationFrame(render); const time = Date.now();
    bg.frame(time);
    cur.x += (target.x - cur.x) * 0.08; cur.y += (target.y - cur.y) * 0.08;
    galaxyGroup.rotation.x = cur.x; galaxyGroup.rotation.y = cur.y; galaxyGroup.updateMatrixWorld();
    starfield.rotation.y = time * 0.00003; starMat.uniforms.uTime.value = time * 0.001;
    nebGroup.children.forEach(s => { const u = s.userData; u.angle += u.rotSpeed; s.position.x = Math.cos(u.angle) * u.r; s.position.z = Math.sin(u.angle) * u.r; });
    diskMat.uniforms.uTime.value = time * 0.001;   // 吸积盘旋臂流动
    const hoverId = R.hoverId, F = R.focus;   // F: 答案板聚焦集 Map(id→编号) | null
    nodes.forEach((n, idx) => {
      if (n.id !== hoverId && n.id !== dragId) n.angle += n.orbitSpeed;
      if (n.parent) {   // 卫星:位置 = 所属大星 + 本地小轨道(带倾角)
        const p = byId[n.parent], c = Math.cos(n.angle) * n.localR, sn = Math.sin(n.angle) * n.localR;
        n.x = p.x + c; n.y = p.y + sn * n.tilt; n.z = p.z + sn;
      } else {
      const tx = Math.cos(n.angle) * n.orbitRadius, tz = Math.sin(n.angle) * n.orbitRadius, ty = Math.sin(n.angle * 2.2 + idx) * 14;
      if (n.id === dragId) {
        raycaster.setFromCamera(new THREE.Vector2((mouse.x / width) * 2 - 1, -(mouse.y / height) * 2 + 1), camera);
        const plane = new THREE.Plane(new THREE.Vector3(0, 1, 0), -n.y), it = new THREE.Vector3();
        if (raycaster.ray.intersectPlane(plane, it)) { it.applyMatrix4(new THREE.Matrix4().copy(galaxyGroup.matrixWorld).invert()); n.x = it.x; n.z = it.z; n.y += (ty - n.y) * 0.15; n.vx = n.vy = n.vz = 0; }
      } else {
        const k = 0.045, d = 0.82;
        n.vx = (n.vx + (tx - n.x) * k) * d; n.vy = (n.vy + (ty - n.y) * k) * d; n.vz = (n.vz + (tz - n.z) * k) * d;
        n.x += n.vx; n.y += n.vy; n.z += n.vz;
      }
      }
      const s = spritesMap[n.id]; s.position.set(n.x, n.y, n.z);
      const tf = time * 0.0035 + n.orbitRadius * 12.5, tw = 1 + Math.sin(tf) * 0.14 + Math.cos(tf * 2.2) * 0.04;
      const inF = F && F.has(n.id); s.material.opacity = F && !inF ? 0.1 : 1;
      const bsc = n.radius * (n.id === hoverId ? 1.25 : 1) * (inF ? 1.5 : 1) * tw; s.scale.set(bsc * 1.6, bsc * 1.6, 1);
    });
    // 连线
    const lp = [], lc = [];
    const cFaint = [0.30, 0.42, 0.62], cHover = [0.6, 0.78, 1.0];   // 暗淡星座细丝,不再穿过黑洞成亮光柱
    nodes.forEach(n => conns[n.id].forEach(tid => {
      const t = byId[tid]; if (!t) return;
      const hl = hoverId === n.id || hoverId === tid;
      lp.push(n.x, n.y, n.z, t.x, t.y, t.z);
      const both = F && F.has(n.id) && F.has(tid), c = hl || both ? cHover : cFaint, k = F && !both && !hl ? 0.25 : 1;
      lc.push(c[0] * k, c[1] * k, c[2] * k, c[0] * k, c[1] * k, c[2] * k);
      if (time % 12 === 0 && (hl || Math.random() < 0.001)) pulses.push({ s: n.id, t: tid, p: 0, sp: 0.008 + Math.random() * 0.012 });
    }));
    linksGeo.setAttribute('position', new THREE.Float32BufferAttribute(lp, 3));
    linksGeo.setAttribute('color', new THREE.Float32BufferAttribute(lc, 3));
    // 脉冲
    const pp = [];
    for (let i = pulses.length - 1; i >= 0; i--) { const pu = pulses[i], a = byId[pu.s], b = byId[pu.t];
      if (!a || !b) { pulses.splice(i, 1); continue; } pu.p += pu.sp; if (pu.p >= 1) { pulses.splice(i, 1); continue; }
      pp.push(THREE.MathUtils.lerp(a.x, b.x, pu.p), THREE.MathUtils.lerp(a.y, b.y, pu.p), THREE.MathUtils.lerp(a.z, b.z, pu.p)); }
    pulseGeo.setAttribute('position', new THREE.Float32BufferAttribute(pp, 3));

    composer.render();

    // 覆盖层:标签 + 波纹/准星
    octx.clearRect(0, 0, width, height);
    nodes.forEach(n => {
      const s = spritesMap[n.id]; tmp.setFromMatrixPosition(s.matrixWorld).project(camera); if (tmp.z > 1) return;
      const x = (tmp.x * 0.5 + 0.5) * width, y = (-(tmp.y * 0.5) + 0.5) * height, isH = hoverId === n.id, num = F && F.get(n.id);
      if (F && !num && !isH) return;   // 聚焦时只留涉及的标签
      if (!F && n.parent && !isH && camDist > 520) return;   // 文档小星的名字:拉近或悬停才显示,远看只留文件夹名
      if (num) { octx.save(); octx.fillStyle = '#fff'; octx.beginPath(); octx.arc(x, y - n.radius - 30, 9, 0, Math.PI * 2); octx.fill();
        octx.fillStyle = '#0b0e18'; octx.font = '700 11px Inter,sans-serif'; octx.textAlign = 'center'; octx.textBaseline = 'middle'; octx.fillText(String(num), x, y - n.radius - 29.5); octx.restore(); }
      if (isH) { octx.strokeStyle = 'rgba(255,255,255,0.35)'; octx.lineWidth = 0.95; octx.setLineDash([4, 4]); octx.beginPath(); octx.arc(x, y, n.radius * 2.2, time * 0.002, time * 0.002 + Math.PI * 2); octx.stroke(); octx.setLineDash([]); }
      const big = n.kind === 'Folder';
      octx.save(); octx.fillStyle = isH ? '#ffffff' : (big ? 'rgba(255,244,214,0.95)' : 'rgba(226,232,240,0.85)'); octx.font = isH || big ? "600 12px Inter,sans-serif" : "500 11px Inter,sans-serif"; octx.textAlign = 'center';
      octx.shadowColor = 'rgba(0,0,0,0.95)'; octx.shadowBlur = 5; octx.fillText(n.title, x, y - n.radius - 12); octx.restore();
    });
  }
  R = { renderer, composer, scene, bg, c3d, overlay, hud, hint, raf: 0, ro, onMove, onDown, onUp, onLeave, onWheel, hoverId: null, focus: null };
  R.raf = requestAnimationFrame(render);
  return true;
}

// focus(ids): 只点亮这些节点并按顺序编号(传空恢复全图);peek(id): 从外部面板悬停时高亮某颗星
function focus(ids) { if (!R) return; const m = new Map(); (ids || []).forEach((id, i) => { if (!m.has(id)) m.set(id, i + 1); }); R.focus = m.size ? m : null; }
function peek(id) { if (R) R.hoverId = id || null; }
window.__galaxy = { mount, unmount, focus, peek };
