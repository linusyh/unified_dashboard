# Sourced after Guacamole creates CATALINA_BASE and before it starts Tomcat.
xmlstarlet ed --inplace \
  -i '/Server/Service/Connector[@port="8080"]' -t attr -n address -v 127.0.0.1 \
  -u '/Server/Service/Connector[@port="8080"]/@port' -v 8880 \
  "$CATALINA_BASE/conf/server.xml"
