{
  description = "Gnosis VPN test environment";

  # The caches of the e2e VMs (the hoprd-operator installs nix there and accepts the flake config)
  nixConfig = {
    extra-substituters = [
      "https://gnosis-vpn-client.cachix.org"
      "https://gnosis-vpn-testenv.cachix.org"
      "https://hoprnet.cachix.org"
    ];
    extra-trusted-public-keys = [
      "gnosis-vpn-client.cachix.org-1:vCwWNmw598Lc5vXEDmvXL99lJc+mEidm1Imnxy9aqqc="
      "gnosis-vpn-testenv.cachix.org-1:tDzXmlwb/6Ht75MFLrtVSb5S6xWQ78DRsfmqmogd8Dw="
      "hoprnet.cachix.org-1:FzIaDwgsZOy42i2h0qyQ/k9kkggzoeTWmoo/2ehEr90="
    ];
  };

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    treefmt-nix.url = "github:numtide/treefmt-nix";
    # curvy-stress: hopr-strategy needs a newer Rust than nixpkgs has
    rust-overlay.url = "github:oxalica/rust-overlay";
    # Curvy proving keys. The ref hoprd uses: later tags fail to evaluate, same keys.
    curvy-zk-artifacts.url = "github:0xCurvy/rs-sdk/v0.2.0";

    rust-overlay.inputs.nixpkgs.follows = "nixpkgs";
    curvy-zk-artifacts.inputs.nixpkgs.follows = "nixpkgs";
    flake-parts.inputs.nixpkgs-lib.follows = "nixpkgs";
    treefmt-nix.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs =
    inputs:
    inputs.flake-parts.lib.mkFlake { inherit inputs; } {
      imports = [ inputs.treefmt-nix.flakeModule ];
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];
      perSystem =
        {
          config,
          pkgs,
          system,
          ...
        }:
        let
          rust =
            (inputs.rust-overlay.lib.mkRustBin { } pkgs).fromRustupToolchainFile
              ./curvy-stress/rust-toolchain.toml;
        in
        {
          treefmt = {
            projectRootFile = "justfile";

            programs.nixfmt.enable = true;

            programs.deno.enable = true;
            settings.formatter.deno.excludes = [
              "*.toml"
              "*.yml"
              "*.yaml"
            ];

            programs.shellcheck.enable = true;
            # scripts source siblings through $SCRIPT_DIR/$HERE, unresolvable without these two
            programs.shellcheck.external-sources = true;
            programs.shellcheck.source-path = "SCRIPTDIR";

            programs.shfmt.enable = true;
            programs.shfmt.indent_size = 4; # every script here is 4-space; the module default is 2
            # `-s` rewrites "\$X" and "\\" into single quotes, which shellcheck then flags
            programs.shfmt.simplify = false;
          };

          # Host-mode e2e (`just e2e --client-mode host`) drives obscura on this machine
          # rather than in a sidecar: a container cannot join a macOS host's network
          # namespace, so the browser has to run where the tunnel routes actually live.
          devShells.default = pkgs.mkShell {
            packages =
              with pkgs;
              [
                (import ./nix/obscura.nix {
                  inherit pkgs;
                  lib = pkgs.lib;
                })
                nodejs
                gettext
                jq
                # HTTP/3 for the 100 MB pulls in e2e/download.sh
                curl
                # the downloader persona's BitTorrent action
                aria2
                just
                (python3.withPackages (ps: [ ps.pytest ]))
                bats
                opentelemetry-collector
                victoriametrics
                wireguard-tools
                # `just debug` and `virtctl console` (see charts/gvpn-e2e): kubevirt provides virtctl
                kubectl
                kubevirt
                kubernetes-helm
                yq-go
                config.treefmt.build.wrapper
              ]
              ++ pkgs.lib.attrValues config.treefmt.build.programs;
          };

          packages.curvy-stress-bundle = import ./nix/curvy-stress.nix {
            inherit pkgs rust;
            zkKeys = inputs.curvy-zk-artifacts.packages.${system}.curvy-zk-artifacts;
          };

          # Apart from the default shell, which the script tests and the e2e runs enter without Rust.
          devShells.curvy-stress = pkgs.mkShell {
            packages = [
              rust
              pkgs.just
              pkgs.cmake
              pkgs.pkg-config
            ];
            CURVY_ZK_KEYS_DIR = "${inputs.curvy-zk-artifacts.packages.${system}.curvy-zk-artifacts}";
          };

          formatter = config.treefmt.build.wrapper;
        };
    };
}
