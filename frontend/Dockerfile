
# Stage 1: Build React application
FROM node:24-alpine AS build

WORKDIR /app

# Install dependencies first for better Docker caching
COPY package.json package-lock.json ./
RUN npm ci

# Copy frontend source code
COPY . .

# Build production frontend
RUN npm run build

# Stage 2: Serve static files with Nginx
FROM nginx:alpine

# Custom Nginx configuration
COPY nginx/default.conf /etc/nginx/conf.d/default.conf

# Copy compiled React application
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
