# Gateway WhatsApp por QR (dispositivo vinculado, Baileys). Sem porta publicada:
# só o app da clínica fala com ele, pela rede interna do Compose.
FROM node:22-bookworm-slim
ENV NODE_ENV=production
WORKDIR /gw
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund && npm cache clean --force
COPY index.mjs ./
RUN mkdir -p /gw/dados && chown node:node /gw/dados
USER node
CMD ["node", "index.mjs"]
