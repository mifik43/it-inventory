# Sourced by the official Guacamole 1.6 Docker entrypoint after CATALINA_BASE
# has been generated and before Tomcat starts. Keep method/path/status/timing
# only; a query may contain the short-lived JSON-auth bearer payload or token.
guac_server_xml="${CATALINA_BASE:?Missing generated Tomcat base}/conf/server.xml"
if [ ! -f "$guac_server_xml" ]; then
    echo "Missing generated Guacamole Tomcat configuration" >&2
    exit 1
fi
# The official server.xml AccessLogValve uses a single-line quoted pattern.
# This changes the access log format, not authentication or application logs.
sed -i -E '/pattern=/s/pattern="[^"]*"/pattern="%h %m %U %s %D"/g' "$guac_server_xml"
if grep -Eq 'pattern="[^"]*(%r|%q|%\{[^}]+\}[ic])' "$guac_server_xml"; then
    echo "Unsafe request logging pattern remains in Tomcat" >&2
    exit 1
fi
unset guac_server_xml
