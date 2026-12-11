"""Inject /v/ location block into the nginx config serving this app."""
import glob

candidates = (
    glob.glob("/etc/nginx/sites-enabled/*") +
    glob.glob("/etc/nginx/sites-available/*") +
    glob.glob("/etc/nginx/conf.d/*")
)

target = None
for path in sorted(candidates):
    try:
        c = open(path).read()
        if ("tool.momira.travel" in c or "momira" in c or "8501" in c) and "server" in c:
            target = path
            print(f"Found config: {path}")
            print(c[:3000])
            break
    except Exception as e:
        print(f"Skip {path}: {e}")

if target is None:
    print("ERROR: could not find nginx config — /v/ not injected")
else:
    content = open(target).read()
    if "location /v/" in content:
        print("Already has /v/ location — OK")
    else:
        loc = (
            "\n    location /v/ {\n"
            "        alias /opt/momira-tc-tool/vouchers/;\n"
            "        default_type text/html;\n"
            "        add_header Content-Disposition inline;\n"
            "        try_files $uri =404;\n"
            "    }"
        )
        idx = content.rfind("}")
        if idx != -1:
            new = content[:idx] + loc + "\n" + content[idx:]
            open(target, "w").write(new)
            print(f"Injected /v/ location into {target}")
        else:
            print("ERROR: no closing brace found in config")
