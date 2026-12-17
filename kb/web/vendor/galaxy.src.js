// WebGL 知识星系 v4 —— 真实太空:ESO 实拍银河全景做天球 + 引力透镜黑洞 + 恒星色星团。
// window.__galaxy = { mount(container, data, cb), unmount(), focus(ids), peek(id) };  cb = { onSelect(id, kind), onHover(node|null,x,y) }
// 数据:nodes = [{id, kind:'Folder'|'Doc', title, summary, parent?, size?}],edges = [{s, d}]
// 顶层文件夹 = 大星,走主轨道;其下文档 = 小星,组成星团绕所属大星转;根目录文档直接走主轨道。
// 渲染:背景场景(天球/星/星团/吸积盘副本)→ 透镜 pass(以黑洞屏幕位置为中心弯曲画面 + 阴影 + 光子环)
//      → 前景场景(事件视界遮挡 + 吸积盘直射像)→ 辉光。
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { ShaderPass } from 'three/addons/postprocessing/ShaderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';

const SKY_URL = '/vendor/milkyway.jpg';   // ESO/S. Brunier 银河 360° 全景,CC BY 4.0(须署名)
// 恒星色(黑体温度近似 sRGB):O B A F G K M
const SPECTRAL = ['#9bb0ff', '#aabfff', '#cad7ff', '#f8f7ff', '#fff4ea', '#ffd2a1', '#ffb56c'];
const FOLDER_CLASS = [3, 0, 5, 2, 6, 1, 4];            // 文件夹大星依次取的光谱型,彼此可区分
const DOC_WEIGHTS = [0.03, 0.08, 0.12, 0.2, 0.25, 0.2, 0.12];   // 小星光谱型分布(偏黄白,像真实星团)
const RS = 6.0;                                         // 黑洞史瓦西半径(世界单位);阴影 ≈ 2.6 RS
const SHADOW = RS * 2.6;
let R;

function hash(s) { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return (h >>> 0) / 4294967296; }
function rnd(seed) { let x = Math.floor(seed * 1e9) || 1; return () => { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; return ((x >>> 0) % 1e6) / 1e6; }; }
function pickClass(u) { let a = 0; for (let i = 0; i < DOC_WEIGHTS.length; i++) { a += DOC_WEIGHTS[i]; if (u < a) return i; } return 4; }

// 大星:亮核 + 色晕 + 四芒衍射星芒(望远镜支架造成的那种)
function starTexture(color) {
  const S = 256, c = document.createElement('canvas'); c.width = c.height = S; const x = c.getContext('2d'), m = S / 2;
  const g = x.createRadialGradient(m, m, 0, m, m, m);
  g.addColorStop(0, 'rgba(255,255,255,1)'); g.addColorStop(0.04, 'rgba(255,255,255,0.95)'); g.addColorStop(0.1, color);
  g.addColorStop(0.22, color + '55'); g.addColorStop(0.45, color + '14'); g.addColorStop(1, 'rgba(0,0,0,0)');
  x.fillStyle = g; x.fillRect(0, 0, S, S);
  x.globalCompositeOperation = 'lighter';
  for (const [ang, len] of [[0, 1], [Math.PI / 2, 1], [Math.PI / 4, 0.42], [-Math.PI / 4, 0.42]]) {
    x.save(); x.translate(m, m); x.rotate(ang);
    const sg = x.createLinearGradient(-m * len, 0, m * len, 0);
    sg.addColorStop(0, 'rgba(0,0,0,0)'); sg.addColorStop(0.5, 'rgba(255,255,255,0.9)'); sg.addColorStop(1, 'rgba(0,0,0,0)');
    x.fillStyle = sg; x.fillRect(-m * len, -0.9, m * len * 2, 1.8);
    x.restore();
  }
  const t = new THREE.CanvasTexture(c); return t;
}

// 黑洞透镜:点质量透镜方程 β = θ − θE²/θ(θE 内侧采样到对侧 → 爱因斯坦环/次像),阴影内全黑,阴影边缘一圈光子环
const LensShader = {
  uniforms: { tDiffuse: { value: null }, uCenter: { value: new THREE.Vector2(0.5, 0.5) }, uRs: { value: 0.01 }, uAspect: { value: 1 } },
  vertexShader: 'varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.0); }',
  fragmentShader: `uniform sampler2D tDiffuse; uniform vec2 uCenter; uniform float uRs; uniform float uAspect; varying vec2 vUv;
    void main(){
      vec2 d = vUv - uCenter; d.x *= uAspect; float r = length(d);
      float shadow = uRs * 2.6, thetaE = uRs * 3.6;
      vec2 src = d * (1.0 - thetaE*thetaE / max(r*r, 1e-8)); src.x /= uAspect;
      vec3 col = texture2D(tDiffuse, uCenter + src).rgb;
      col *= smoothstep(shadow * 0.985, shadow * 1.05, r);                        // 阴影:光子被捕获,全黑(边缘略软)
      float ring = exp(-pow((r - shadow * 1.04) / (uRs * 0.09), 2.0));             // 光子环:贴着阴影的一圈细亮环
      col += vec3(1.0, 0.86, 0.66) * ring * 0.55;
      gl_FragColor = vec4(col, 1.0);
    }`,
};

// 吸积盘:内热白→橙→外冷红,湍流丝带,多普勒(接近侧更亮偏蓝白),内缘在 ISCO(3 RS)
function diskMaterial(gain) {
  return new THREE.ShaderMaterial({
    uniforms: { uTime: { value: 0 }, uGain: { value: gain } }, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide,
    vertexShader: 'varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.0); }',
    extensions: { derivatives: true },
    fragmentShader: `varying vec2 vUv; uniform float uTime; uniform float uGain;
      float h(vec2 p){p=fract(p*vec2(123.34,456.21));p+=dot(p,p+45.32);return fract(p.x*p.y);}
      float hp(vec2 i,float per){ i.x=mod(i.x,per); return h(i); }        // x 方向按 per 周期:绕一圈首尾相接,没有接缝
      float nzp(vec2 p,float per){vec2 i=floor(p),f=fract(p);vec2 u=f*f*(3.-2.*f);
        return mix(mix(hp(i,per),hp(i+vec2(1.,0.),per),u.x),mix(hp(i+vec2(0.,1.),per),hp(i+vec2(1.,1.),per),u.x),u.y);}
      float fbmp(vec2 p,float per,float fw){ float v=0.,a=.5;                // fw:一个像素跨多少噪声单位;比像素还细的倍频换成均值,不出摩尔纹
        for(int i=0;i<5;i++){ float k=smoothstep(0.9,0.3,fw); v+=a*mix(0.5,nzp(p,per),k); p*=2.; per*=2.; fw*=2.; a*=.5; } return v; }
      void main(){
        vec2 c=(vUv-0.5)*2.0; float r=length(c); float ang=atan(c.y,c.x);
        float inner=0.24, edge=smoothstep(inner, inner+0.04, r)*smoothstep(1.0, 0.55, r);
        if(edge<=0.001) discard;
        // 开普勒差速(内圈转得快)。原来直接用 uTime 累加,条纹随时间越卷越密,开久了细到亚像素 → 像电磁干扰的摩尔纹。
        // 改成两相流动:每相只卷 T 秒就重置,两相交叉淡入淡出,卷绕程度有上限。
        const float N=18.0, T=3.0, TAU=6.2831853;
        float om=0.35/max(r*r,0.06), base=ang+2.2/max(r,0.2);
        float p0=fract(uTime/T), p1=fract(uTime/T+0.5), w0=1.0-abs(2.0*p0-1.0);
        vec2 q0=vec2((base-om*p0*T)*N/TAU, r*14.0), q1=vec2((base-om*p1*T)*N/TAU, r*14.0+31.0);
        float fr=fwidth(r), fwx=(length(fwidth(c))/max(r,1e-3) + (2.2/(r*r) + 0.7*T/(r*r*r))*fr)*N/TAU;   // 解析求导,避开 atan 的 ±π 跳变
        float fw=max(fwx, fr*14.0);
        float streak = w0*fbmp(q0,N,fw) + (1.0-w0)*fbmp(q1,N,fw);                // 沿轨道拉长的湍流丝带
        float dens = edge * (0.45 + 0.75*streak) * pow(inner/max(r,inner), 1.1);   // 越靠内越亮
        float beam = pow(clamp(0.5 + 0.5*cos(ang - 0.4), 0.0, 1.0), 2.2);          // 多普勒增亮
        dens *= mix(0.35, 1.25, beam);
        vec3 hot=vec3(1.0,0.9,0.74), mid=vec3(1.0,0.56,0.2), cold=vec3(0.66,0.18,0.05);
        vec3 col = mix(mix(hot, mid, smoothstep(0.26,0.5,r)), cold, smoothstep(0.5,1.0,r));
        col = mix(col, vec3(0.92,0.9,1.0), beam*0.15);
        gl_FragColor = vec4(min(col*dens*uGain, vec3(1.6)), 1.0);   // 加法混合:直接加颜色(不再被 alpha 再乘一次)
      }`,
  });
}

// 小星(文档):一次 draw call 的点精灵;高斯核 + 淡晕,大小/透明度逐点可调(聚焦、悬停)
const DOT_VERT = `uniform float uScale; attribute float aSize; attribute float aAlpha; varying vec3 vColor; varying float vAlpha;
  void main(){ vColor=color; vAlpha=aAlpha; vec4 mv=modelViewMatrix*vec4(position,1.0); gl_Position=projectionMatrix*mv;
    gl_PointSize=max(aSize*uScale/-mv.z, uScale/700.0); }`;   // uScale = 1100 × 像素比
const DOT_FRAG = `varying vec3 vColor; varying float vAlpha;
  void main(){ float d=length(gl_PointCoord-0.5)*2.0; if(d>1.0) discard;
    float core=exp(-d*d*14.0), halo=exp(-d*4.0)*0.4; float a=(core+halo)*vAlpha;
    gl_FragColor=vec4(mix(vColor, vec3(1.0), core*0.55)*a, a); }`;

function unmount() {
  if (!R) return;
  cancelAnimationFrame(R.raf); R.ro && R.ro.disconnect();
  R.c3d.removeEventListener('mousemove', R.onMove); R.c3d.removeEventListener('mousedown', R.onDown);
  window.removeEventListener('mouseup', R.onUp); R.c3d.removeEventListener('mouseleave', R.onLeave); R.c3d.removeEventListener('wheel', R.onWheel);
  [R.back, R.front].forEach(sc => sc.traverse(o => { if (o.geometry) o.geometry.dispose(); if (o.material) { const m = o.material; (Array.isArray(m) ? m : [m]).forEach(mm => { mm.map && mm.map.dispose(); mm.dispose(); }); } }));
  try { R.composer.dispose && R.composer.dispose(); R.renderer.dispose(); } catch (e) {}
  window.removeEventListener('keydown', R.onKey);
  [R.c3d, R.overlay, R.credit, R.backBtn].forEach(el => { if (el && el.parentNode) el.parentNode.removeChild(el); });
  R = null;
}

function mount(container, data, cb) {
  cb = cb || {};
  try { const t = document.createElement('canvas'); if (!(t.getContext('webgl2') || t.getContext('webgl'))) return false; } catch (e) { return false; }
  unmount();
  const rawNodes = (data.nodes || []).slice(0, 3000);   // ponytail: 上限防卡顿;文档过万时按文件夹聚合成一颗"星团光斑"
  if (!rawNodes.length) return false;
  const ids0 = new Set(rawNodes.map(n => n.id));
  const edges = (data.edges || []).filter(e => ids0.has(e.s) && ids0.has(e.d));
  if (getComputedStyle(container).position === 'static') container.style.position = 'relative';

  // --- 节点 → 轨道模型 ---
  const primaries = rawNodes.filter(d => !(d.parent && ids0.has(d.parent)));
  const kids = {}; rawNodes.forEach(d => { if (d.parent && ids0.has(d.parent)) kids[d.parent] = (kids[d.parent] || 0) + 1; });
  const folderColor = {}; primaries.filter(d => d.kind === 'Folder').forEach((d, i) => { folderColor[d.id] = SPECTRAL[FOLDER_CLASS[i % FOLDER_CLASS.length]]; });
  const nodes = rawNodes.map(d => {
    const r = rnd(hash(d.id)); const base = { id: d.id, title: d.title || d.id, summary: d.summary || '', kind: d.kind, vx: 0, vy: 0, vz: 0, x: 0, y: 0, z: 0 };
    const pi = primaries.indexOf(d);
    if (pi >= 0) {
      const orbitRadius = 150 + ((pi % 3) + 1) * 80;
      const angle = (pi * 2 * Math.PI) / primaries.length + (r() - 0.5) * 0.4;
      const big = d.kind === 'Folder';
      return Object.assign(base, { angle, orbitRadius, x: Math.cos(angle) * orbitRadius, z: Math.sin(angle) * orbitRadius, orbitSpeed: 0.00025 + 0.05 / orbitRadius / orbitRadius,
        radius: big ? 13 + Math.min(Math.sqrt(d.size || 0) * 1.6, 16) : 3.2,
        color: big ? folderColor[d.id] : SPECTRAL[pickClass(r())], big });
    }
    // 星团成员:各自在倾斜的小轨道上绕大星转;半径随星团规模开方增长并封顶,越往中心越密
    const M = kids[d.parent] || 1, Rc = Math.min(62, 14 + 3.2 * Math.sqrt(M)), lr = Rc * (0.22 + 0.78 * Math.pow(r(), 0.75));
    return Object.assign(base, { parent: d.parent, angle: r() * Math.PI * 2, localR: lr,
      orbitSpeed: 0.0035 * Math.pow(14 / lr, 1.5), inc: (r() - 0.5) * 2.4, phi: r() * Math.PI * 2,
      radius: 2.2 + r() * 1.4, color: SPECTRAL[pickClass(r())] });
  });
  const byId = {}; nodes.forEach(n => byId[n.id] = n);
  const bigs = nodes.filter(n => n.big), dots = nodes.filter(n => !n.big);
  const conns = {}; nodes.forEach(n => conns[n.id] = []);
  const weak = new Set();   // 结构推断的关联:平时不画(上千条会糊成一片),悬停或聚焦到两端时才显示
  edges.forEach(e => { if (conns[e.s]) { conns[e.s].push(e.d); if (e.weak) weak.add(e.s + '\n' + e.d); } });

  let width = container.clientWidth || 800, height = container.clientHeight || 600;
  const c3d = document.createElement('canvas');
  c3d.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;z-index:10;background:#000;cursor:grab;border-radius:14px;';
  container.appendChild(c3d);
  const overlay = document.createElement('canvas');
  overlay.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;z-index:20;pointer-events:none;';
  container.appendChild(overlay);
  const credit = document.createElement('div');
  credit.style.cssText = 'position:absolute;right:14px;bottom:10px;z-index:30;pointer-events:none;font:10px/1 -apple-system,system-ui,sans-serif;color:rgba(148,163,184,0.55);';
  credit.textContent = '银河背景 © ESO/S. Brunier · CC BY 4.0';
  container.appendChild(credit);
  const backBtn = document.createElement('button');
  backBtn.style.cssText = 'position:absolute;left:14px;top:12px;z-index:30;display:none;padding:6px 12px;border-radius:999px;border:1px solid rgba(148,163,184,0.35);background:rgba(8,12,24,0.6);color:#e2e8f0;font:12px -apple-system,system-ui,sans-serif;cursor:pointer;backdrop-filter:blur(6px);';
  backBtn.textContent = '← 返回星系  Esc';
  container.appendChild(backBtn);

  const back = new THREE.Scene(), front = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, width / height, 1, 12000);   // 远平面要盖住天球(半径 4000)+ 最远镜头距离 1800,否则拉远时天球远端被裁成一块黑圆
  camera.position.set(0, 270, 690); camera.lookAt(0, -10, 0);
  const renderer = new THREE.WebGLRenderer({ canvas: c3d, antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.5));   // 1.5 倍封顶:2 倍高分屏上单帧约 16ms,降一档给低配机留余量
  renderer.setSize(width, height); renderer.setClearColor(0x000000, 1);
  const dotScale = { value: 1500 * renderer.getPixelRatio() };

  // 天球:实拍银河全景贴在大球内壁(scale.x=-1 消除内壁镜像),倾斜让银河带斜穿画面,银心落在黑洞后方
  const skyMat = new THREE.ShaderMaterial({
    uniforms: { map: { value: null }, uGain: { value: 0.0 } }, side: THREE.BackSide, depthWrite: false,
    vertexShader: 'varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.0); }',
    fragmentShader: `uniform sampler2D map; uniform float uGain; varying vec2 vUv;
      void main(){ vec3 c=texture2D(map,vUv).rgb; c=pow(max(c-0.04,0.0)/0.96, vec3(1.45))*uGain; gl_FragColor=vec4(c,1.0); }`,
  });
  new THREE.TextureLoader().load(SKY_URL, t => { t.anisotropy = renderer.capabilities.getMaxAnisotropy(); skyMat.uniforms.map.value = t; skyMat.uniforms.uGain.value = 0.5; });
  const sky = new THREE.Mesh(new THREE.SphereGeometry(4000, 96, 64), skyMat); sky.scale.x = -1; sky.rotation.y = -Math.PI / 2;  // 银心 → -z
  const skyTilt = new THREE.Group(); skyTilt.add(sky);
  const skyHolder = new THREE.Group(); skyHolder.add(skyTilt); back.add(skyHolder);

  const galaxy = new THREE.Group(); back.add(galaxy);
  const galaxyFront = new THREE.Group(); front.add(galaxyFront);

  // 银盘尘埃星:很淡的小星,给近景一点纵深(不闪烁 —— 太空里星不闪)
  {
    const n = 2200, p = new Float32Array(n * 3), c = new Float32Array(n * 3), s = new Float32Array(n), a = new Float32Array(n), r = rnd(0.137);
    const col = new THREE.Color();
    for (let i = 0; i < n; i++) {
      const rr = 90 + Math.pow(r(), 1.4) * 760, th = r() * Math.PI * 2;
      p[i * 3] = Math.cos(th) * rr; p[i * 3 + 2] = Math.sin(th) * rr; p[i * 3 + 1] = (r() - 0.5) * 40 * (1 - rr / 900);
      col.set(SPECTRAL[pickClass(r())]); c[i * 3] = col.r; c[i * 3 + 1] = col.g; c[i * 3 + 2] = col.b;
      s[i] = 0.5 + r() * 1.1; a[i] = 0.25 + r() * 0.35;
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.BufferAttribute(p, 3)); g.setAttribute('color', new THREE.BufferAttribute(c, 3));
    g.setAttribute('aSize', new THREE.BufferAttribute(s, 1)); g.setAttribute('aAlpha', new THREE.BufferAttribute(a, 1));
    galaxy.add(new THREE.Points(g, new THREE.ShaderMaterial({ uniforms: { uScale: dotScale }, vertexShader: DOT_VERT, fragmentShader: DOT_FRAG, vertexColors: true, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false })));
  }

  // 轨道:极淡的参考圈
  for (let i = 1; i <= 3; i++) {
    const radius = 150 + i * 80, pts = [];
    for (let j = 0; j <= 160; j++) { const th = (j / 160) * Math.PI * 2; pts.push(Math.cos(th) * radius, 0, Math.sin(th) * radius); }
    const g = new THREE.BufferGeometry(); g.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
    galaxy.add(new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0x9fb4d8, transparent: true, opacity: 0.05, blending: THREE.AdditiveBlending })));
  }

  // 黑洞:吸积盘两份 —— 背景场景里一份(被透镜弯成环绕阴影的弧),前景场景里一份(直射像,压在阴影前面)
  const diskGeo = new THREE.RingGeometry(RS * 3, RS * 14, 256, 8);
  const diskBackMat = diskMaterial(0.5), diskFrontMat = diskMaterial(0.85);
  const diskBack = new THREE.Mesh(diskGeo, diskBackMat), diskFront = new THREE.Mesh(diskGeo, diskFrontMat);
  diskBack.rotation.x = diskFront.rotation.x = Math.PI / 2 - 0.09;
  galaxy.add(diskBack); galaxyFront.add(diskFront);
  const horizon = new THREE.Mesh(new THREE.SphereGeometry(SHADOW, 48, 32), new THREE.MeshBasicMaterial({ color: 0x000000 }));
  horizon.renderOrder = -1; galaxyFront.add(horizon);   // 只写深度和黑色:遮住盘的后半圈

  // 大星(文件夹):精灵
  const texCache = {}, sprites = {};
  bigs.forEach(n => {
    if (!texCache[n.color]) texCache[n.color] = starTexture(n.color);
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: texCache[n.color], transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
    s.userData.nodeId = n.id; galaxy.add(s); sprites[n.id] = s;
  });
  // 小星(文档):一个 Points
  const dp = new Float32Array(dots.length * 3), dc = new Float32Array(dots.length * 3), ds = new Float32Array(dots.length), da = new Float32Array(dots.length);
  { const col = new THREE.Color(); dots.forEach((n, i) => { col.set(n.color); dc[i * 3] = col.r; dc[i * 3 + 1] = col.g; dc[i * 3 + 2] = col.b; }); }
  const dotGeo = new THREE.BufferGeometry();
  const aPos = new THREE.BufferAttribute(dp, 3), aSize = new THREE.BufferAttribute(ds, 1), aAlpha = new THREE.BufferAttribute(da, 1);
  dotGeo.setAttribute('position', aPos); dotGeo.setAttribute('color', new THREE.BufferAttribute(dc, 3)); dotGeo.setAttribute('aSize', aSize); dotGeo.setAttribute('aAlpha', aAlpha);
  const dotPoints = new THREE.Points(dotGeo, new THREE.ShaderMaterial({ uniforms: { uScale: dotScale }, vertexShader: DOT_VERT, fragmentShader: DOT_FRAG, vertexColors: true, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
  dotPoints.frustumCulled = false; galaxy.add(dotPoints);

  // 连线:暗淡细丝
  const linksGeo = new THREE.BufferGeometry();
  galaxy.add(new THREE.LineSegments(linksGeo, new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.35, blending: THREE.AdditiveBlending })));

  // 合成:背景 → 透镜 → 前景(不清色,只清深度)→ 辉光
  const composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(back, camera));
  const lens = new ShaderPass(LensShader); composer.addPass(lens);
  const frontPass = new RenderPass(front, camera); frontPass.clear = false; frontPass.clearDepth = true; composer.addPass(frontPass);
  const bloom = new UnrealBloomPass(new THREE.Vector2(width, height), 0.8, 0.45, 0.72); composer.addPass(bloom);

  const octx = overlay.getContext('2d');
  function resize() {
    width = container.clientWidth || 1; height = container.clientHeight || 1;
    renderer.setSize(width, height); composer.setSize(width, height); camera.aspect = width / height; camera.updateProjectionMatrix();
    const dpr = window.devicePixelRatio || 1;
    overlay.width = width * dpr; overlay.height = height * dpr; overlay.style.width = width + 'px'; overlay.style.height = height + 'px'; octx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  const ro = new ResizeObserver(resize); ro.observe(container); resize();

  // 交互:拖空白旋转、拖大星换轨、滚轮缩放;星系尺度只能点大星(和没有文件夹的散星),点大星镜头飞进它的星团后才能点小星
  const mouse = { x: 0, y: 0 }, prev = { x: 0, y: 0 };
  let orbiting = false, dragId = null, downId = null, downX = 0, downY = 0, zoomId = null;
  const target = { x: 0.32, y: -0.15 }, cur = { x: 0.32, y: -0.15 };
  const raycaster = new THREE.Raycaster(), nm = new THREE.Vector2(), tmp = new THREE.Vector3();
  function hitTest(px, py) {
    const rect = c3d.getBoundingClientRect(); nm.x = (px / rect.width) * 2 - 1; nm.y = -(py / rect.height) * 2 + 1;
    raycaster.setFromCamera(nm, camera); let hit = null, min = Infinity;
    for (const n of nodes) { if (n.parent && n.parent !== zoomId && !(R.focus && R.focus.has(n.id))) continue; tmp.set(n.x, n.y, n.z).applyMatrix4(galaxy.matrixWorld);
      if (raycaster.ray.distanceToPoint(tmp) < Math.max(n.radius * 1.3, 4.5)) { const dcam = raycaster.ray.origin.distanceTo(tmp); if (dcam < min) { min = dcam; hit = n; } } }
    return hit;
  }
  const onMove = (e) => {
    const rect = c3d.getBoundingClientRect(); const x = e.clientX - rect.left, y = e.clientY - rect.top; mouse.x = x; mouse.y = y;
    if (dragId) return;
    if (orbiting) { target.y += (x - prev.x) * 0.005; target.x = Math.max(-0.15, Math.min(1.2, target.x + (y - prev.y) * 0.005)); prev.x = x; prev.y = y; c3d.style.cursor = 'grabbing'; return; }
    const hit = hitTest(x, y); R.hoverId = hit ? hit.id : null;
    c3d.style.cursor = hit ? 'pointer' : 'grab';
    cb.onHover && cb.onHover(hit || null, e.clientX, e.clientY);
  };
  const onDown = (e) => {
    const rect = c3d.getBoundingClientRect(); const x = e.clientX - rect.left, y = e.clientY - rect.top; mouse.x = x; mouse.y = y; prev.x = x; prev.y = y; downX = x; downY = y;
    const hit = hitTest(x, y); if (hit) { downId = hit.id; if (!hit.parent) dragId = hit.id; R.hoverId = null; cb.onHover && cb.onHover(null, 0, 0); } else { orbiting = true; }
  };
  const onUp = () => {
    if (downId) { const n = byId[downId], click = Math.hypot(mouse.x - downX, mouse.y - downY) < 5;   // 拖大星换轨不算点击
      if (n && click) { if (n.big && n.id !== zoomId) zoomTo(n.id); cb.onSelect && cb.onSelect(downId, n.kind); }
      downId = dragId = null; }
    orbiting = false; c3d.style.cursor = 'grab';
  };
  function zoomTo(id) { zoomId = id; const M = kids[id] || 1; zoomDist = Math.max(70, Math.min(62, 14 + 3.2 * Math.sqrt(M)) * 3.4); backBtn.style.display = 'block'; }
  function exitZoom() { zoomId = null; backBtn.style.display = 'none'; }
  backBtn.onclick = exitZoom;
  const onKey = (e) => { if (e.key === 'Escape' && zoomId) exitZoom(); };
  window.addEventListener('keydown', onKey);
  const onLeave = () => { dragId = downId = null; orbiting = false; R.hoverId = null; cb.onHover && cb.onHover(null, 0, 0); };
  const camTarget = new THREE.Vector3(0, -10, 0), camDir = camera.position.clone().sub(camTarget).normalize();
  {   // 天球定向:把(银心方向, 银河北极)对到(初始视线, 视线的"上"转 28°),换到 skyHolder 本地坐标里
    const inv = new THREE.Quaternion().setFromEuler(new THREE.Euler(cur.x, cur.y, 0)).invert();
    const v = camDir.clone().negate().applyQuaternion(inv);
    const up = new THREE.Vector3(0, 1, 0).applyQuaternion(inv); up.sub(v.clone().multiplyScalar(up.dot(v))).normalize().applyAxisAngle(v, 0.49);
    const basis = (f, u) => new THREE.Matrix4().makeBasis(f, u, new THREE.Vector3().crossVectors(f, u));
    const m = basis(v, up).multiply(basis(new THREE.Vector3(0, 0, -1), new THREE.Vector3(0, 1, 0)).transpose());
    skyTilt.quaternion.setFromRotationMatrix(m);
  }
  const home = camTarget.clone(), goal = new THREE.Vector3();
  let camDist = camera.position.distanceTo(camTarget), userDist = camDist, zoomDist = 160;
  const onWheel = (e) => {   // 星团里滚远到一定程度自动退回星系
    e.preventDefault(); const k = Math.exp(e.deltaY * 0.0015);
    if (zoomId) { zoomDist = Math.max(20, zoomDist * k); if (zoomDist > 650) exitZoom(); }
    else userDist = Math.max(70, Math.min(1800, userDist * k));
  };
  c3d.addEventListener('wheel', onWheel, { passive: false });
  c3d.addEventListener('mousemove', onMove); c3d.addEventListener('mousedown', onDown); c3d.addEventListener('mouseleave', onLeave); window.addEventListener('mouseup', onUp);

  const bhW = new THREE.Vector3(), tanHalf = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
  function render() {
    R.raf = requestAnimationFrame(render); const time = performance.now();
    cur.x += (target.x - cur.x) * 0.08; cur.y += (target.y - cur.y) * 0.08;
    for (const g of [galaxy, galaxyFront, skyHolder]) { g.rotation.x = cur.x; g.rotation.y = cur.y; g.updateMatrixWorld(); }
    diskBackMat.uniforms.uTime.value = diskFrontMat.uniforms.uTime.value = time * 0.001;

    const hoverId = R.hoverId, F = R.focus;
    nodes.forEach((n, idx) => {
      if (n.id !== hoverId && n.id !== dragId) n.angle += n.orbitSpeed;
      if (n.parent) {
        const p = byId[n.parent], ca = Math.cos(n.angle) * n.localR, sa = Math.sin(n.angle) * n.localR;
        const y = sa * Math.sin(n.inc), z0 = sa * Math.cos(n.inc), cp = Math.cos(n.phi), sp = Math.sin(n.phi);
        n.x = p.x + ca * cp + z0 * sp; n.y = p.y + y; n.z = p.z - ca * sp + z0 * cp;
        return;
      }
      const tx = Math.cos(n.angle) * n.orbitRadius, tz = Math.sin(n.angle) * n.orbitRadius, ty = Math.sin(n.angle * 2.2 + idx) * 10;
      if (n.id === dragId) {
        raycaster.setFromCamera(new THREE.Vector2((mouse.x / width) * 2 - 1, -(mouse.y / height) * 2 + 1), camera);
        const plane = new THREE.Plane(new THREE.Vector3(0, 1, 0), -n.y), it = new THREE.Vector3();
        if (raycaster.ray.intersectPlane(plane, it)) { it.applyMatrix4(new THREE.Matrix4().copy(galaxy.matrixWorld).invert()); n.x = it.x; n.z = it.z; n.y += (ty - n.y) * 0.15; n.vx = n.vy = n.vz = 0; }
      } else {
        const k = 0.045, d = 0.82;
        n.vx = (n.vx + (tx - n.x) * k) * d; n.vy = (n.vy + (ty - n.y) * k) * d; n.vz = (n.vz + (tz - n.z) * k) * d;
        n.x += n.vx; n.y += n.vy; n.z += n.vz;
      }
    });
    bigs.forEach(n => {
      const s = sprites[n.id], inF = F && F.has(n.id); s.position.set(n.x, n.y, n.z);
      s.material.opacity = F ? (inF ? 1 : 0.15) : (zoomId && n.id !== zoomId ? 0.5 : 1);
      const sc = n.radius * 2.4 * (n.id === hoverId ? 1.2 : 1) * (inF ? 1.3 : 1) * (n.id === zoomId ? 0.55 : 1); s.scale.set(sc, sc, 1);   // 飞进星团后大星缩小,别让光晕糊住小星
    });
    dots.forEach((n, i) => {
      dp[i * 3] = n.x; dp[i * 3 + 1] = n.y; dp[i * 3 + 2] = n.z;
      const inF = F && F.has(n.id), hov = n.id === hoverId;
      ds[i] = n.radius * (hov ? 2.2 : 1) * (inF ? 2.4 : 1); da[i] = hov ? 1 : F ? (inF ? 1 : 0.12) : (zoomId && n.parent !== zoomId ? 0.3 : 1);
    });
    aPos.needsUpdate = aSize.needsUpdate = aAlpha.needsUpdate = true;

    const lp = [], lc = [];
    nodes.forEach(n => conns[n.id].forEach(tid => {
      const t = byId[tid]; if (!t) return;
      const hl = hoverId === n.id || hoverId === tid, both = F && F.has(n.id) && F.has(tid);
      if (!hl && !both && weak.has(n.id + '\n' + tid)) return;
      const c = hl || both ? [0.6, 0.75, 1.0] : [0.25, 0.32, 0.45], k = F && !both && !hl ? 0.25 : 1;
      lp.push(n.x, n.y, n.z, t.x, t.y, t.z); lc.push(c[0] * k, c[1] * k, c[2] * k, c[0] * k, c[1] * k, c[2] * k);
    }));
    linksGeo.setAttribute('position', new THREE.Float32BufferAttribute(lp, 3));
    linksGeo.setAttribute('color', new THREE.Float32BufferAttribute(lc, 3));

    const zb = zoomId && byId[zoomId];
    if (zb) goal.set(zb.x, zb.y, zb.z).applyMatrix4(galaxy.matrixWorld); else goal.copy(home);
    camTarget.lerp(goal, 0.1); camDist += ((zb ? zoomDist : userDist) - camDist) * 0.1;
    camera.position.copy(camTarget).addScaledVector(camDir, camDist); camera.lookAt(camTarget);

    // 透镜参数:黑洞的屏幕位置和屏幕尺度(史瓦西半径 / 视场高度)
    bhW.setFromMatrixPosition(galaxy.matrixWorld); const dist = camera.position.distanceTo(bhW); bhW.project(camera);
    lens.uniforms.uCenter.value.set(bhW.x * 0.5 + 0.5, bhW.y * 0.5 + 0.5);
    lens.uniforms.uRs.value = RS / (2 * dist * tanHalf); lens.uniforms.uAspect.value = width / height;

    composer.render();

    // 标签:文件夹名常显;文档名只在悬停、聚焦,或拉近看小星团时显示
    octx.clearRect(0, 0, width, height);
    nodes.forEach(n => {
      tmp.set(n.x, n.y, n.z).applyMatrix4(galaxy.matrixWorld).project(camera); if (tmp.z > 1) return;
      const x = (tmp.x * 0.5 + 0.5) * width, y = (-(tmp.y * 0.5) + 0.5) * height, isH = hoverId === n.id, num = F && F.get(n.id);
      if (F && !num && !isH) return;
      if (!F && !n.big && !isH && !(n.parent && n.parent === zoomId && (kids[zoomId] || 0) <= 60)) return;
      const off = n.big ? n.radius * 0.9 + 8 : 9;
      if (num) { octx.save(); octx.fillStyle = '#fff'; octx.beginPath(); octx.arc(x, y - off - 18, 9, 0, Math.PI * 2); octx.fill();
        octx.fillStyle = '#0b0e18'; octx.font = '700 11px Inter,sans-serif'; octx.textAlign = 'center'; octx.textBaseline = 'middle'; octx.fillText(String(num), x, y - off - 17.5); octx.restore(); }
      octx.save(); octx.fillStyle = isH ? '#ffffff' : (n.big ? 'rgba(241,245,249,0.92)' : 'rgba(203,213,225,0.82)');
      octx.font = n.big || isH ? '600 12px Inter,sans-serif' : '500 11px Inter,sans-serif'; octx.textAlign = 'center';
      octx.shadowColor = 'rgba(0,0,0,0.95)'; octx.shadowBlur = 6; octx.fillText(n.title, x, y - off); octx.restore();
    });
  }
  R = { renderer, composer, back, front, c3d, overlay, credit, backBtn, raf: 0, ro, onMove, onDown, onUp, onLeave, onWheel, onKey, exitZoom, hoverId: null, focus: null };
  R.raf = requestAnimationFrame(render);
  return true;
}

// focus(ids): 只点亮这些节点并按顺序编号(传空恢复全图);peek(id): 从外部面板悬停时高亮某颗星
function focus(ids) { if (!R) return; const m = new Map(); (ids || []).forEach((id, i) => { if (!m.has(id)) m.set(id, i + 1); }); R.focus = m.size ? m : null; if (m.size) R.exitZoom(); }
function peek(id) { if (R) R.hoverId = id || null; }
window.__galaxy = { mount, unmount, focus, peek };
