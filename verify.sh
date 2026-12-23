set -euo pipefail
export LC_ALL=C
src=$(realpath "$(dirname "$0")")
out=$(realpath -m "${RATTLE_BUILD:-$PWD/rattle-build}")
threads=${RATTLE_THREADS:-8}
compiler=${RATTLE:-rattle}
mkdir -p "$out"
tree=$(realpath "${RATTLE_SOURCE:?请设置 RATTLE_SOURCE 指向 Rattle 完整源码或归档}")
if [[ -f "$tree" ]]; then
    digest=$(sha256sum "$tree" | cut -d' ' -f1)
    if [[ "$digest" != 4e5d430bc3da0ac290af65d97899923e08cb2941e95258d198666c8b752446f0 ]]; then
        printf 'Rattle 源码归档与 3237c14 不符，请检查版本或指定已解压的源码目录\n' >&2
        exit 1
    fi
    if [[ ! -e "$out/source.ready" ]]; then
        printf '正在展开 Rattle、AnTT 和 x86-model 源码\n'
        mkdir -p "$out/source"
        tar -xf "$tree" --strip-components=1 -C "$out/source"
        touch "$out/source.ready"
    fi
    tree=$out/source
fi
if [[ -f "$tree/rattle/bootstrap/steps.sh" ]]; then tree=$tree/rattle; fi
cd "$tree"
source bootstrap/steps.sh

libraries() {
    sed -En '/name = "(compiler_logic|stated_logic|logic|linux_logic)"/,/^\)/ s|.*"//([^"]+)": "([^"]+)".*|\1 \2|p' bazel/BUILD.bazel |
        sed -e 's|^antt:std |antt/lib |;s|^antt:native |antt/lib/native |;s|^antt:text |antt/lib/native-text |;s|^antt:reals |antt/lib/reals |;s|^antt:|antt/port/|' \
            -e "s|^logic/linux/table |$out/table |"
}

logic=(--threads "$threads" --logic-hashes "$out/logic.hashes")
while read -r folder library; do
    logic+=(--logic "$library=$folder/src")
done < <(libraries)

check_logic() {
    if [[ ! -f "$out/table.ready" ]]; then
        mkdir -p "$out/table"
        write_call_table "$out/table/src"
        touch "$out/table.ready"
    fi
    libraries | while read -r folder library; do
        mapfile -t paths < <(find -L "$folder/src" -name '*.antt' -printf '%P\n' | sort)
        bash bazel/hash_library.sh "$library" "$folder/src" "${paths[@]}"
    done > "$out/logic.hashes"
    printf '正在检查 Rattle 逻辑和 Linux 模型\n'
    "$compiler" logic --crate-name linux_logic --output "$out/logic" "${logic[@]}"
}

checked=("${logic[@]}" --checked-logic "$out/logic")
interfaces=()
contracts=()
theorems=()
objects=()
for unit in $(crates library/std); do
    key=$(name "$unit")
    contracts+=(--contracts "$out/$key.contracts")
    theorems+=("$out/$key.theorem")
    objects+=("$out/$key.rto")
done

inputs() {
    local key
    interfaces=()
    for key in "$@"; do
        interfaces+=(--interface "$out/$key.rti" --codegen-interface "$out/$key.rtc")
    done
}

verify_library() {
    local unit=$1 key file dep depth module
    local specs=() proofs=() selection=() below=() names=() deps=() exports=()
    key=$(name "$unit")
    local base=$out/$key root=$unit/src/lib.rt
    local common=(--crate-name "$key" --library-crates "$key")
    for dep in $(dependencies "$unit"); do deps+=("$(name "$dep")"); done
    inputs "${deps[@]}"
    for dep in $(crates "$unit"); do
        names+=("$(name "$dep")")
        if [[ "$dep" != "$unit" ]]; then
            below+=(--contracts "$out/$(name "$dep").contracts")
            exports+=("$out/$(name "$dep").rtg")
        fi
    done
    while read -r file; do
        specs+=(--antt "${file#"$unit/specs/"}=$file")
    done < <(find "$unit/specs" -name '*.antt' | sort)
    while read -r file; do
        proofs+=(--antt "${file#"$unit/proofs/"}=$file")
        if [[ "$file" = "$unit"/proofs/Impls.antt || "$file" = "$unit"/proofs/Impls/* ]]; then
            specs+=(--antt "../${file#"$unit/"}=$file")
        fi
    done < <(test ! -d "$unit/proofs" || find "$unit/proofs" -name '*.antt' | sort)
    depth=$(sed -nE 's/.*needs_type_depth = ([0-9]+),/\1/p' "$unit/BUILD.bazel")
    local limits=()
    if [[ -n "$depth" ]]; then limits+=(--max-type-depth "$depth"); fi
    while read -r module; do
        selection+=(--unproved-module "$module")
    done < <(sed -nE '/^    unproved = \[/,/^    \],/ s/^ +"([^"]+)",/\1/p' "$unit/BUILD.bazel")
    printf '正在生成标准库 %s 的接口和契约\n' "$key"
    "$compiler" interface "${common[@]}" "${interfaces[@]}" --threads "$threads" --output "$base.rti" --codegen-output "$base.rtc" "$root"
    "$compiler" bodies "${common[@]}" "${interfaces[@]}" --threads "$threads" --output "$base.rtb" --export-output "$base.rtg" "$root"
    "$compiler" object "${common[@]}" --threads "$threads" --output "$base.rto" "$base.rtb" "${exports[@]}"
    "$compiler" contracts --crate-name "$key" --library-crates "$(IFS=,; echo "${names[*]}")" "${limits[@]}" "${checked[@]}" "${interfaces[@]}" "${below[@]}" "${specs[@]}" --output "$base.contracts" "$root"
    printf '正在验证标准库 %s 的证明和类型\n' "$key"
    "$compiler" theorem "${common[@]}" "${limits[@]}" "${checked[@]}" "${interfaces[@]}" "${below[@]}" --contracts "$base.contracts" "${proofs[@]}" --sliced "${selection[@]}" --output "$base.theorem" "$root"
    "$compiler" typing "${common[@]}" "${checked[@]}" "${below[@]}" --sliced --output "$base.typing" "$base.theorem"
}

inputs core std
main="$src/src/main.rt"
app=(--crate-name daemon --env "daemon/SCHEMA=$(cat "${GUIX_SCHEMA:-$src/schema.sql}")")
app+=(--env "daemon/CONFIG=${GUIX_CONFIG:-/etc/guix}")
app+=(--env "daemon/BZIP2=${GUIX_BZIP2:-yes}")
app+=(--env "daemon/STORE=${GUIX_STORE:-/gnu/store}" --env "daemon/STATE=${GUIX_STATE:-/var/guix}" --env "daemon/LOG=${GUIX_LOG:-/var/log/guix}" --env "daemon/BIN=${GUIX_BIN:-/usr/local/bin}" --env "daemon/SYSTEM=${GUIX_SYSTEM:-x86_64-linux}" --env "daemon/VERSION=${GUIX_VERSION:-development}" --env "daemon/URLS=${GUIX_URLS:-https://bordeaux.guix.gnu.org https://ci.guix.gnu.org}" --env "daemon/OFFLOAD=${GUIX_OFFLOAD:-yes}" --env "daemon/SLIRP=${SLIRP4NETNS:-slirp4netns}")
app+=(--env "daemon/GUILE_PATH=${GUILE_LOAD_PATH:-}" --env "daemon/GUILE_COMPILED=${GUILE_LOAD_COMPILED_PATH:-}")
proof=(--spec "Lib.antt=$src/specs/Lib.antt" --antt "Lib.antt=$src/proofs/Lib.antt"
       --antt "Invariants.antt=$src/proofs/Invariants.antt")

check_daemon() {
    local mark
    for mark in '#![total]' '#![never_panics]'; do
        if ! grep -Fxq "$mark" "$main"; then
            printf 'guix-daemon 入口文件缺少 %s 默认契约\n' "$mark" >&2
            exit 1
        fi
    done
    printf '正在验证 guix-daemon 的全部函数，要求无 panic，除 #[partial] 外还要求终止\n'
    "$compiler" theorem "${app[@]}" "${checked[@]}" "${interfaces[@]}" "${contracts[@]}" "${proof[@]}" --output "$out/daemon.theorem" "$main"
    printf '正在检查 guix-daemon 定理中的 MIR 类型和静态初始化\n'
    "$compiler" typing "${app[@]}" "${checked[@]}" "${contracts[@]}" --output "$out/daemon.typing" "$out/daemon.theorem"
}

build_daemon() {
    local symbol
    local axioms=()
    sed -En 's/^ +pub safe fn ([a-zA-Z_][a-zA-Z0-9_]*)\(.*/\1/p' "$src/src/ffi.rt" | sort > "$out/ffi.declared"
    while read -r symbol; do
        axioms+=(--axiom "daemon::ffi::$symbol")
    done < "$out/ffi.declared"
    check_daemon
    printf '正在连接外部 C 库\n'
    "$compiler" object "${app[@]}" --baseline "${interfaces[@]}" --threads "$threads" --output "$out/daemon.rto" "$main"
    "$compiler" imports "${app[@]}" --output "$out/imports.o" "${objects[@]}" "$out/daemon.rto"
    "${CC:-cc}" -O2 -Wall -Wextra -std=gnu11 ${CPPFLAGS--DHAVE_BZLIB_H} ${CFLAGS:-} "$out/imports.o" "$src"/ffi/*.c ${LDFLAGS:-} -o "$out/image" ${LIBS:--lsqlite3 -lgcrypt -lz -lbz2 -lcurl -llzma -lzstd -lgit2 -lguile-3.0} -pthread
    printf '正在核对最终证明和 FFI 假设\n'
    "$compiler" verdict "$@" "${app[@]}" "${checked[@]}" --output "$out/guix-daemon" --image "$out/image" "${axioms[@]}" --foreign-stack 524288 "${theorems[@]}" "$out/daemon.theorem"
    awk -v RS='' '/^axiom / {
        if ($0 !~ /\n    #\[never_panics\]\n/) {
            print "外部假设缺少 #[never_panics] 契约", $2 > "/dev/stderr"
            exit 1
        }
        print substr($0, 1, index($0, "\n") - 1)
    }' "$out/guix-daemon.axioms" |
        sed -E 's/^axiom daemon::ffi::([a-zA-Z_][a-zA-Z0-9_]*), of the symbol `\1`$/\1/' |
        sort > "$out/ffi.used"
    if [[ ! -s "$out/ffi.declared" ]] || ! cmp "$out/ffi.declared" "$out/ffi.used"; then
        printf '验证器的外部假设与 FFI 声明不一致\n' >&2
        exit 1
    fi
    printf '已核对 %s 条外部 C 接口声明及其无 panic 假设\n' "$(wc -l < "$out/ffi.used")"
}

case "$1" in
    logic) check_logic ;;
    library)
        check_logic
        for unit in $(crates library/std); do verify_library "$unit"; done
        ;;
    mir) "$compiler" mir "${app[@]}" "${interfaces[@]}" --threads "$threads" --output "$out/daemon.rtm" "$main" ;;
    check) check_daemon ;;
    build) build_daemon ;;
    release) build_daemon -O3 --whole-program ;;
    *) exit 2 ;;
esac
