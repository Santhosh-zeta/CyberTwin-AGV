# Security Policy

This project is a research/educational prototype. The default Docker stack runs
Mosquitto with `allow_anonymous true`, published only on the Pi's own address
(`127.0.0.1:1883`), and the API accepts browser calls only from the origins in
`CORS_ORIGINS`. Set `CYBERTWIN_API_TOKEN` to require a token for `POST /command`.
**Do not expose it to the public internet** without a broker password and TLS.

To report a vulnerability, open a private security advisory on GitHub or email
iamsanthosh2425@gmail.com.
