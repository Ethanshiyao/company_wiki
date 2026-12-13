# 前端本地依赖(vendor)

## galaxy.bundle.js —— WebGL 知识星系(真实太空)
首页知识星图。天球 = ESO 实拍银河 360° 全景(`milkyway.jpg`,ESO/S. Brunier,CC BY 4.0,页面右下角已署名);
中心黑洞 = 屏幕空间引力透镜(背景被弯成爱因斯坦环)+ 阴影 + 光子环 + 多普勒吸积盘;
顶层文件夹 = 带衍射星芒的大星,文档 = 恒星色小星,组成星团绕所属大星转。
打包成单个自包含 IIFE,**离线可用、不走 CDN**;WebGL 不可用/加载失败时首页自动回退零依赖 SVG 星图。

- 源码:`galaxy.src.js`(本目录),暴露 `window.__galaxy = { mount(container, data, cb), unmount(), focus(ids), peek(id) }`。
- 依赖:`three@0.160`(打进 bundle)。由 FastAPI 的 `/vendor/{name}` 路由提供(见 kb/app.py)。
- 天球图重做:原图 https://www.eso.org/public/images/eso0932a/ ,`sips -s format jpeg -s formatOptions 70 -z 2048 4096 eso0932a.jpg --out milkyway.jpg`。

### 重新打包(改了 galaxy.src.js 后)
```bash
mkdir -p /tmp/gb && cd /tmp/gb && npm init -y
npm i three@0.160.0 && npm i -D esbuild
cp <repo>/kb/web/vendor/galaxy.src.js .
./node_modules/.bin/esbuild galaxy.src.js --bundle --minify --format=iife --target=es2019 \
  --outfile=<repo>/kb/web/vendor/galaxy.bundle.js
```
