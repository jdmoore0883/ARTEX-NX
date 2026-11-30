#!/usr/bin/env bash
#
# Install the scanner toolchain the tool agent exposes. Safe to re-run.
# On Kali/Debian these ship in the distro repos; the ProjectDiscovery suite is
# installed via Go. Adjust the package manager for other distros.
#
set -uo pipefail

echo "==> apt packages"
apt-get update -y || true
apt-get install -y nmap sqlmap whatweb wafw00f nikto gobuster ffuf dnsutils \
    whois jq golang-go seclists gh 2>/dev/null || true
# gh (GitHub CLI) powers the `github-dork` tool. It needs a token to search code:
#   export GH_TOKEN=...   (or GITHUB_TOKEN) in the agent's environment
# A fine-grained PAT with only public-repo read is enough for public code search.

# ProjectDiscovery + others via Go (httpx, nuclei, katana, subfinder, dalfox)
if command -v go >/dev/null; then
  export GOBIN=/usr/local/bin
  echo "==> go install projectdiscovery + dalfox (this can take a few minutes)"
  go install github.com/projectdiscovery/httpx/cmd/httpx@latest        || true
  go install github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest   || true
  go install github.com/projectdiscovery/katana/cmd/katana@latest      || true
  go install github.com/projectdiscovery/subfinder/v2/cmd/subfinder@latest || true
  go install github.com/hahwul/dalfox/v2@latest                        || true
fi

if command -v nuclei >/dev/null; then
  echo "==> updating nuclei templates"
  nuclei -update-templates >/dev/null 2>&1 || true
fi

echo
echo "==> installed tool check:"
for t in nmap httpx nuclei katana ffuf dalfox sqlmap subfinder whatweb curl; do
  if command -v "$t" >/dev/null; then echo "  [ok]   $t"; else echo "  [MISS] $t"; fi
done
echo
echo "Restart the agent so /health reflects the new tools:"
echo "  sudo systemctl restart artexnx-agent"
