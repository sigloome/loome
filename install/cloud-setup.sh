#!/bin/sh
# Set up a cloud agent session with `loome init --env cloud`.
#
# Runs from an existing loome checkout or clones loome first, then clones/restores
# the project repo and optional env repo in a fresh HOME with the `cloud` profile
# (only tightens posture; secrets come from cloud environment variables via loome's
# `env` secret resolver fallback). Safe to rerun on an existing project checkout.
#
# Usage:
#   sh install/cloud-setup.sh --project-url URL [--env-url URL|DIR] [--project-dir DIR]
#                             [--loome-dir DIR] [--loome-url URL] [--clone-repos] [--dry-run]
#
# Environment variable defaults (flags override):
#   LOOME_PROJECT_URL  project repo git URL (required unless --project-url is given)
#   LOOME_ENV_URL      private env repo git URL or local checkout (optional)
#   LOOME_PROJECT_DIR  destination directory for the project repo (optional)
#   LOOME_DIR          existing loome checkout (default: script's repo, or $HOME/code/loome)
#   LOOME_URL          loome git URL to clone when LOOME_DIR is missing
#   LOOME_CLONE_REPOS  set to 1 to pass --clone-repos
set -eu

project_url=${LOOME_PROJECT_URL:-}
env_url=${LOOME_ENV_URL:-}
project_dir=${LOOME_PROJECT_DIR:-}
loome_dir=${LOOME_DIR:-}
loome_url=${LOOME_URL:-}
clone_repos=${LOOME_CLONE_REPOS:-0}
dry_run=0

usage() {
  cat >&2 <<'EOF'
Usage: sh install/cloud-setup.sh --project-url URL [options]

Options:
  --project-url URL   Project repo git URL (or set LOOME_PROJECT_URL)
  --env-url URL|DIR   Personal env repo git URL or path (or set LOOME_ENV_URL)
  --project-dir DIR   Target directory for the project repo (or set LOOME_PROJECT_DIR)
  --loome-dir DIR     loome source checkout directory (or set LOOME_DIR)
  --loome-url URL     loome git URL to clone if --loome-dir is not a checkout
  --clone-repos       Also clone registered business repos
  --dry-run           Show the init plan without writing anything
  -h, --help          Show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project-url) [ "$#" -ge 2 ] || { usage; exit 2; }; project_url=$2; shift 2 ;;
    --env-url)     [ "$#" -ge 2 ] || { usage; exit 2; }; env_url=$2; shift 2 ;;
    --project-dir) [ "$#" -ge 2 ] || { usage; exit 2; }; project_dir=$2; shift 2 ;;
    --loome-dir)   [ "$#" -ge 2 ] || { usage; exit 2; }; loome_dir=$2; shift 2 ;;
    --loome-url)   [ "$#" -ge 2 ] || { usage; exit 2; }; loome_url=$2; shift 2 ;;
    --clone-repos) clone_repos=1; shift ;;
    --dry-run)     dry_run=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             printf 'cloud-setup.sh: unknown argument: %s\n' "$1" >&2; usage; exit 2 ;;
  esac
done

if [ -z "$project_url" ] && [ -z "$project_dir" ]; then
  printf 'cloud-setup.sh: --project-url (or LOOME_PROJECT_URL) is required\n' >&2
  usage
  exit 2
fi

if [ -z "$loome_dir" ]; then
  script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
  candidate=$(CDPATH= cd -- "$script_dir/.." && pwd)
  if [ -f "$candidate/install/loome.py" ]; then
    loome_dir=$candidate
  else
    loome_dir="$HOME/code/loome"
  fi
fi

if [ ! -f "$loome_dir/install/loome.py" ]; then
  if [ -z "$loome_url" ]; then
    printf 'cloud-setup.sh: %s has no install/loome.py; pass --loome-dir or --loome-url\n' "$loome_dir" >&2
    exit 2
  fi
  if [ "$dry_run" -eq 1 ]; then
    printf 'cloud-setup.sh: would clone %s into %s\n' "$loome_url" "$loome_dir"
    exit 0
  fi
  mkdir -p "$(dirname -- "$loome_dir")"
  git clone -q -- "$loome_url" "$loome_dir"
fi

set -- python3 "$loome_dir/install/loome.py" init --env cloud --yes

if [ -n "$project_dir" ]; then
  set -- "$@" --to "$project_dir"
  if [ -n "$project_url" ] && [ ! -e "$project_dir/.git" ]; then
    set -- "$@" --clone "$project_url"
  fi
elif [ -n "$project_url" ]; then
  set -- "$@" --clone "$project_url"
fi

if [ -n "$env_url" ]; then
  set -- "$@" --person "$env_url"
fi

if [ "$clone_repos" = "1" ]; then
  set -- "$@" --clone-repos
fi

if [ "$dry_run" -eq 1 ]; then
  set -- "$@" --dry-run
fi

exec "$@"
