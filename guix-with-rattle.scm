(use-modules (gnu packages package-management)
             (guix build-system trivial)
             (guix gexp)
             (guix packages))

(let* ((root (dirname (canonicalize-path (current-filename))))
       (daemon (primitive-load (string-append root "/guix.scm")))
       (commands
        (file-union "rattle-commands"
                    `(("bin/guix-daemon" ,(file-append daemon "/bin/guix-daemon"))
                      ("share/guix/guix-daemon.axioms"
                       ,(file-append daemon "/share/guix/guix-daemon.axioms"))))))
  (package
    (inherit guix)
    (name "guix-with-rattle")
    (source #f)
    (replacement #f)
    (supported-systems '("x86_64-linux"))
    (outputs '("out"))
    (build-system trivial-build-system)
    (native-inputs '())
    (inputs (list guix daemon))
    (arguments
     (list #:modules '((guix build union))
           #:builder
           #~(begin
               (use-modules (guix build union))
               (format #t "组合 Guix 客户端与 Rattle daemon~%")
               (union-build #$output (list #$commands #$guix)
                            #:resolve-collision car)
               (unless (equal? (canonicalize-path (string-append #$output "/bin/guix-daemon"))
                               #$(file-append daemon "/bin/guix-daemon"))
                 (error "未选中 Rattle daemon")))))
    (synopsis "Guix client with the Rattle build daemon")))
