(use-modules (gnu image)
             (gnu packages virtualization)
             (gnu services)
             (gnu services base)
             (gnu system)
             (gnu system image)
             (gnu system shadow)
             (gnu system vm)
             (gnu tests)
             (gnu tests base)
             (guix gexp)
             (guix modules)
             (guix profiles)
             (guix store))

(define root (dirname (canonicalize-path (current-filename))))
(define client (primitive-load (string-append root "/guix-with-rattle.scm")))
(define daemon (primitive-load (string-append root "/guix.scm")))

(define base
  (operating-system-with-gc-roots
   (operating-system-with-console-syslog (simple-operating-system))
   (list (profile
          (name "hello-build-dependencies")
          (content %hello-dependencies-manifest)))))

(define (guest privileged?)
  (marionette-operating-system
   (operating-system
     (inherit base)
     (kernel-arguments '("console=ttyS0"))
     (users (cons (user-account (name "user") (group "users"))
                  %base-user-accounts))
     (services
      (modify-services (operating-system-user-services base)
        (guix-service-type config =>
          (guix-configuration
            (inherit config)
            (guix client)
            (privileged? privileged?))))))
   #:imported-modules '((gnu services herd) (guix combinators))))

(define (test name privileged?)
  (define disk
    (image
     (operating-system (guest privileged?))
     (format 'compressed-qcow2)
     (volatile-root? #f)
     (shared-store? #f)
     (partition-table-type 'mbr)
     (partitions
      (list (partition
             (size (* 4 (expt 2 30)))
             (offset (* 512 2048))
             (flags '(boot))
             (label "root"))))))
  (gexp->derivation
   name
   (with-imported-modules (source-module-closure '((gnu build marionette)))
     #~(begin
         (use-modules (gnu build marionette) (srfi srfi-64))
         (define machine
           (make-marionette
            (list (string-append #$qemu-minimal "/bin/" (qemu-command))
                  #$@(common-qemu-options (system-image disk) '()
                                          #:image-format "qcow2" #:rw-image? #t)
                  "-cpu" "max" "-m" "2048" "-smp" "2"
                  "-nographic" "-serial" "stdio" "-snapshot")))
         (test-runner-current (system-test-runner #$output))
         (test-begin "guix-daemon")
         (test-assert "Shepherd 启动 Guix 服务"
           (marionette-eval '(begin
                               (use-modules (gnu services herd))
                               (start-service 'guix-daemon))
                             machine))
         #$(guix-daemon-test-cases #~machine)
         (test-assert "正在运行独立构建的 Rattle daemon"
           (marionette-eval
            '(begin
               (use-modules (ice-9 ftw) (srfi srfi-1))
               (any (lambda (pid)
                      (equal? (false-if-exception
                               (readlink (string-append "/proc/" pid "/exe")))
                              #$(file-append daemon "/bin/guix-daemon")))
                    (scandir "/proc" string->number)))
            machine))
         (test-end)))))

(with-store store
  (list (run-with-store store (test "rattle-daemon-test" #t))
        (run-with-store store (test "rattle-daemon-unprivileged-test" #f))))
