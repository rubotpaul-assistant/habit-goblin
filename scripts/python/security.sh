#!/usr/bin/env bash
# scripts/security.sh - Run security checks with Bandit and Safety
# Usage: ./scripts/security.sh [--full] [--verbose] [--help]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$(dirname "$SCRIPT_DIR")")"

FULL=false
VERBOSE=false

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --full)
            FULL=true
            shift
            ;;
        --verbose)
            VERBOSE=true
            shift
            ;;
        --help)
            cat << EOF
Usage: $(basename "$0") [OPTIONS]

Run security checks using Bandit and Safety.

OPTIONS:
    --full      Run comprehensive security scan
    --verbose   Show detailed output
    --help      Display this help message

EXIT CODES:
    0           No security issues found
    1           Security issues found
    2           Error running checks

EXAMPLES:
    $(basename "$0")             # Run basic security checks
    $(basename "$0") --full      # Run comprehensive scan
    $(basename "$0") --verbose   # Show detailed output
EOF
            exit 0
            ;;
        *)
            echo "Error: Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

cd "$PROJECT_ROOT"

# Set verbosity
if $VERBOSE; then
    set -x
fi

echo "=== Security Checks (Bandit) ==="

# Run Bandit
if $VERBOSE; then
    echo "Running Bandit security scanner..."
fi
bandit -r habit_goblin/ || { echo "✗ Bandit found issues" >&2; exit 1; }

echo "=== Security Checks (pip-audit) ==="

# Run pip-audit for dependency vulnerability scanning
if $VERBOSE; then
    echo "Running pip-audit dependency checker..."
fi

# Build ignore flags for known transitive dependency vulnerabilities
# that cannot be fixed (no fix available or deprecated transitive deps).
# Each entry should have a corresponding tracking issue.
PIP_AUDIT_ARGS=()
if [ -f "$PROJECT_ROOT/.pip-audit-known-vulnerabilities" ]; then
    while IFS= read -r line; do
        # Strip inline comments and trim whitespace
        vuln_id="${line%%#*}"
        vuln_id="${vuln_id%"${vuln_id##*[![:space:]]}"}"
        # Skip empty lines
        [[ -z "$vuln_id" ]] && continue
        PIP_AUDIT_ARGS+=(--ignore-vuln "$vuln_id")
    done < "$PROJECT_ROOT/.pip-audit-known-vulnerabilities"
fi

pip-audit --requirement requirements.txt "${PIP_AUDIT_ARGS[@]}" || {
    echo "✗ pip-audit found issues" >&2
    exit 1
}

if $FULL; then
    echo "=== Comprehensive Security Scan ==="

    # Check for hardcoded secrets
    if command -v detect-secrets &> /dev/null; then
        if $VERBOSE; then
            echo "Running detect-secrets scan..."
        fi
        detect-secrets scan . || true
    fi
fi

echo "✓ Security checks passed"
exit 0
