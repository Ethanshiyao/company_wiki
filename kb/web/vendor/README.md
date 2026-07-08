# 前端本地依赖(vendor)

## galaxy.bundle.js —— WebGL 知识星系
首页知识星图的 WebGL 版本(three.js + UnrealBloom 辉光),打包成单个自包含 IIFE 文件,
**离线可用、不走 CDN**。加载失败或浏览器不支持 WebGL 时,首页自动回退到零依赖 SVG 星图。

- 源码:`galaxy.src.js`(本目录),暴露 `window.__galaxy = { mount(container, data, cb), unmount() }`。
- 由 FastAPI 的 `/vendor/{name}` 路由提供(见 kb/app.py)。

### 重新打包(改了 galaxy.src.js 后)
```bash
mkdir -p /tmp/gb && cd /tmp/gb && npm init -y
npm i three@0.160.0 && npm i -D esbuild
cp <repo>/kb/web/vendor/galaxy.src.js .
./node_modules/.bin/esbuild galaxy.src.js --bundle --minify --format=iife --target=es2019 \
  --outfile=<repo>/kb/web/vendor/galaxy.bundle.js
```
