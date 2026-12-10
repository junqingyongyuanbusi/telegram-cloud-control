# 多阶段构建：node 构建静态产物 → nginx 托管
# 构建上下文：仓库根目录（见 docker-compose.yml），便于打入根目录 VERSION 真源
FROM node:24-alpine AS build
WORKDIR /app

COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund

COPY frontend/index.html frontend/vite.config.ts frontend/tsconfig.json frontend/tsconfig.node.json ./
COPY frontend/public ./public
COPY frontend/src ./src
# VERSION 放在依赖安装之后：日常提交只改 VERSION 时不击穿 npm ci 缓存层
COPY VERSION ./VERSION
RUN npm run build

FROM nginx:1.27-alpine AS runtime
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1/ || exit 1

CMD ["nginx", "-g", "daemon off;"]
