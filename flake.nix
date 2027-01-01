{
  description = "MonkeyTester-Plugin-Build-Local: MonkeyTester build plugin that builds on its own host";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-25.11";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachSystem [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ] (system:
      let
        pkgs = import nixpkgs { inherit system; };
        python = pkgs.python3;
        git = pkgs.git;
        src = pkgs.lib.cleanSource ./.;

        plugin = pkgs.writeShellApplication {
          name = "monkeytester-build-local";
          runtimeInputs = [ python git ];
          text = ''
            export PLUGIN_PORT="''${PLUGIN_PORT:-8094}"
            exec python3 ${src}/build_plugin.py "$@"
          '';
        };

        tests = pkgs.writeShellApplication {
          name = "monkeytester-build-local-tests";
          runtimeInputs = [ python git ];
          text = ''
            cd ${src}
            exec python3 -m unittest discover -s tests -v "$@"
          '';
        };

        # check-xcode: preflight gate for iOS builds. Xcode is Apple software that nix
        # cannot install, so this verifies a manual install is present and is the active
        # developer directory. Run it on the Mac after installing Xcode:
        #   nix run .#check-xcode
        # It exits 0 only when Xcode is installed AND selected; otherwise it prints what
        # is wrong and how to fix it, and exits non-zero.
        checkXcode = pkgs.writeShellApplication {
          name = "check-xcode";
          runtimeInputs = [ pkgs.coreutils ];
          text = ''
            if [ "$(uname -s)" != "Darwin" ]; then
              echo "check-xcode: Xcode is Apple software (macOS only); this host is $(uname -s)." >&2
              echo "There is no Xcode to verify here." >&2
              exit 1
            fi
            # Xcode and its command-line tools live in the system paths, not the nix store.
            export PATH="/usr/bin:/bin:/usr/sbin:/sbin:''${PATH:-}"
            if [ ! -d /Applications/Xcode.app ]; then
              echo "check-xcode: Xcode is not installed (/Applications/Xcode.app is missing)." >&2
              echo "Install it from the Mac App Store or developer.apple.com, then re-run." >&2
              exit 1
            fi
            devdir="$(xcode-select -p 2>/dev/null || true)"
            if [ "$devdir" != "/Applications/Xcode.app/Contents/Developer" ]; then
              echo "check-xcode: xcode-select points at '$devdir', not Xcode." >&2
              echo "Fix with: sudo xcode-select --switch /Applications/Xcode.app/Contents/Developer" >&2
              exit 1
            fi
            if ! xcodebuild -version; then
              echo "check-xcode: xcodebuild failed even though Xcode is present." >&2
              exit 1
            fi
            echo "check-xcode: OK - Xcode is installed and is the active developer directory."
          '';
        };
      in {
        packages.default = plugin;
        packages.monkeytester-build-local = plugin;
        packages.check-xcode = checkXcode;

        # nix run .#            -> build-local plugin on :8094
        # nix run .#tests       -> unit tests against the fake Gitea/GitHub
        # nix run .#check-xcode -> verify Xcode is installed (iOS build preflight)
        apps.default = { type = "app"; program = "${plugin}/bin/monkeytester-build-local"; };
        apps.tests = { type = "app"; program = "${tests}/bin/monkeytester-build-local-tests"; };
        apps.check-xcode = { type = "app"; program = "${checkXcode}/bin/check-xcode"; };

        devShells.default = pkgs.mkShell { packages = [ python git ]; };
      });
}
