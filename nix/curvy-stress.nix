# curvy-stress for a machine without Nix: unpacked at /, it runs as /opt/curvy-stress/curvy-stress.
{
  pkgs,
  rust,
  zkKeys,
}:
let
  binary =
    (pkgs.makeRustPlatform {
      cargo = rust;
      rustc = rust;
    }).buildRustPackage
      {
        pname = "curvy-stress";
        version = "0.1.0";
        # Without the docs: every new bundle is an upload.
        src = pkgs.lib.fileset.toSource {
          root = ../curvy-stress;
          fileset = pkgs.lib.fileset.unions [
            ../curvy-stress/Cargo.toml
            ../curvy-stress/Cargo.lock
            ../curvy-stress/src
          ];
        };
        cargoLock.lockFile = ../curvy-stress/Cargo.lock;
        nativeBuildInputs = [
          pkgs.cmake
          pkgs.pkg-config
        ];
        dontUseCmakeConfigure = true;
        # The proxy test builds a TLS client, which wants roots.
        nativeCheckInputs = [ pkgs.cacert ];
      };
in
pkgs.runCommand "curvy-stress-bundle.tar.gz" { passthru = { inherit binary; }; } ''
  mkdir -p opt/curvy-stress
  ln -s ${binary}/bin/curvy-stress opt/curvy-stress/curvy-stress
  ln -s ${zkKeys} opt/curvy-stress/zk
  tar czf $out --owner=0 --group=0 --mtime=@1 opt \
    -C / $(sed 's|^/||' ${
      pkgs.closureInfo {
        rootPaths = [
          binary
          zkKeys
        ];
      }
    }/store-paths)
''
