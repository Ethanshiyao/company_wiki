# 前端本地依赖(vendor)

## galaxy.bundle.js —— WebGL 知识星系(3D ORBITAL KNOWLEDGE CORE)
首页知识星图的 WebGL 版本,忠实移植参考「个人知识星核」的星系:三层 =
**OGL 全屏星云/星场着色器**(底)+ **three.js 轨道场景**(中心核 + 同心轨道环 + 衍射星芒节点 +
星座连线 + 行进脉冲,透明 + UnrealBloom)+ **2D 覆盖标签层**(CORE/标题/悬停准星)。
打包成单个自包含 IIFE,**离线可用、不走 CDN**;WebGL 不可用/加载失败时首页自动回退零依赖 SVG 星图。

- 源码:`galaxy.src.js`(本目录),暴露 `window.__galaxy = { mount(container, data, cb), unmount() }`。
- 依赖:`three@0.160` + `ogl@1.0.11`(均打进 bundle)。由 FastAPI 的 `/vendor/{name}` 路由提供(见 kb/app.py)。

### 重新打包(改了 galaxy.src.js 后)
```bash
mkdir -p /tmp/gb && cd /tmp/gb && npm init -y
npm i three@0.160.0 ogl@1.0.11 && npm i -D esbuild
cp <repo>/kb/web/vendor/galaxy.src.js .
./node_modules/.bin/esbuild galaxy.src.js --bundle --minify --format=iife --target=es2019 \
  --outfile=<repo>/kb/web/vendor/galaxy.bundle.js
```
