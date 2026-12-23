(use-modules (gnu packages)
             ((gnu packages backup) #:select (disarchive))
             ((gnu packages bdw-gc) #:select (libgc))
             (gnu packages compression)
             (gnu packages curl)
             ((gnu packages guile) #:select (guile-3.0-latest))
             ((gnu packages version-control) #:select (libgit2))
             ((gnu packages nss) #:select (nss-certs))
             (gnu packages gnupg)
             (gnu packages containers)
             ((gnu packages linux) #:select (nftables))
             (gnu packages package-management)
             (gnu packages python)
             (gnu packages sqlite)
             (guix build-system gnu)
             (guix gexp)
             ((guix licenses) #:prefix license:)
             (guix packages))

(let ((compiler (specification->package "rattle@0.0-0.3237c14"))
      (here (dirname (canonicalize-path (current-filename)))))
  (define (build-file? file stat)
    (let ((name (string-drop file (+ 1 (string-length here)))))
      (case (stat:type stat)
        ((directory) (member name '("src" "specs" "proofs" "ffi")))
        ((regular)
         (or (member name '("COPYING" "schema.sql" "verify.sh" "tests.py" "test_support.py"
                            "src/usage.txt" "src/mirrors.scm"))
             (and (string-prefix? "src/" name) (string-suffix? ".rt" name))
             (and (or (string-prefix? "specs/" name) (string-prefix? "proofs/" name))
                  (string-suffix? ".antt" name))
             (and (string-prefix? "ffi/" name)
                  (or (string-suffix? ".c" name) (string-suffix? ".h" name)))))
        (else #f))))

  (package
    (name "guix-daemon-rattle")
    (version "1.5.0-3237c14")
    (source (local-file here "daemon" #:recursive? #t #:select? build-file?))
    (build-system gnu-build-system)
    (supported-systems '("x86_64-linux"))
    (native-inputs (list compiler python lzip zstd))
    (inputs (list guix libgcrypt libgpg-error sqlite zlib bzip2 slirp4netns nftables
                  curl nss-certs xz `(,zstd "lib") libgit2 guile-3.0-latest libgc disarchive))
    (arguments
     (list
      #:strip-binaries? #f
      #:phases
      #~(modify-phases %standard-phases
          (delete 'bootstrap)
          (replace 'configure
            (lambda _
              (setenv "RATTLE_BUILD" (string-append (getcwd) "/build"))
              (setenv "CC" "gcc")
              (setenv "CPPFLAGS"
                      (string-append "-I" #$(file-append guile-3.0-latest "/include/guile/3.0")
                                     " -DHAVE_BZLIB_H -DHAVE_LIBNFTABLES -DGUIX_CA_DIRECTORY=\""
                                     #$(file-append nss-certs "/etc/ssl/certs") "\""))
              (setenv "LIBS" "-lsqlite3 -lgcrypt -lz -lbz2 -lnftables -lcurl -llzma -lzstd -lgit2 -lguile-3.0")
              (setenv "RATTLE_SOURCE" #$(package-source compiler))
              (setenv "RATTLE_THREADS" (number->string (min 10 (parallel-job-count))))
              (setenv "GUIX_VERSION" #$version)
              (setenv "GUIX_BIN" #$(file-append guix "/bin"))
              (setenv "SLIRP4NETNS" #$(file-append slirp4netns "/bin/slirp4netns"))))
          (replace 'build
            (lambda _
              (invoke "bash" "verify.sh" "library")
              (invoke "bash" "verify.sh" "release")))
          (replace 'install
            (lambda _
              (install-file "build/guix-daemon" (string-append #$output "/bin"))
              (install-file "build/guix-daemon.axioms" (string-append #$output "/share/guix"))))
          (delete 'check)
          (add-after 'install 'check
            (lambda* (#:key tests? #:allow-other-keys)
              (when tests?
                (invoke "python3" "tests.py" (string-append #$output "/bin/guix-daemon"))))))))
    (home-page "https://github.com/po1onius/guix-daemon-rt")
    (synopsis "Guix build daemon written in Rattle")
    (description "This build of guix-daemon serves the Guix store protocol on
x86-64 Linux.  It installs the list of foreign assumptions alongside the
daemon and checks the installed executable with an isolated store.")
    (license license:gpl3+)))
