FROM node:22-slim

WORKDIR /srv/plugin-runtime

COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund

COPY src ./src

EXPOSE 8095
CMD ["node", "src/server.js"]
