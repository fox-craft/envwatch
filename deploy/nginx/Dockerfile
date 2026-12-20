# The stack's only public port, with the month-swipe viewer it serves. Build context: repository root.
FROM nginx:1.27-alpine
COPY deploy/nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY viewer /usr/share/nginx/viewer
