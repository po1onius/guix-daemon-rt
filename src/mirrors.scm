(define-module (daemon mirrors)
  #:use-module (guix base16)
  #:use-module (guix build download)
  #:use-module (guix build utils)
  #:use-module (ice-9 match)
  #:use-module (ice-9 sandbox)
  #:use-module (srfi srfi-1)
  #:use-module (web uri)
  #:autoload (guix build download-nar) (download-nar)
  #:autoload (guix swh) (swh-download-directory-by-nar-hash swh-download)
  #:export (ignore-imports))

(define-syntax-rule (ignore-imports modules ...) #t)

(define bindings
  (append '(((daemon mirrors) (ignore-imports . use-modules))
            ((guile) lambda begin define list quote symbol? symbol->string
             string-append (noop . current-module) (noop . module-autoload!))
            ((guix base16) bytevector->base16-string base16-string->bytevector)
            ((guix base32) bytevector->base32-string bytevector->nix-base32-string
             base32-string->bytevector nix-base32-string->bytevector)
            ((rnrs bytevectors) bytevector? bytevector=? bytevector-length
             bytevector-u8-ref bytevector->u8-list u8-list->bytevector
             utf8->string string->utf8))
          core-bindings string-bindings list-bindings pair-bindings
          alist-bindings iteration-bindings number-bindings predicate-bindings))

(define (read-data port)
  (with-fluids ((read-eval? #f))
    (parameterize ((read-hash-procedures '()))
      (let loop ((forms '()))
        (let ((form (read port)))
          (if (eof-object? form)
              (match (reverse forms)
                ((form) form)
                (many (cons 'begin many)))
              (loop (cons form forms))))))))

(define (read-config file)
  (if (string-null? file)
      '()
      (call-with-port (open file (logior O_NOFOLLOW O_RDONLY)) read-data)))

(define (content-urls file name algorithm hash)
  (if (string-null? file)
      '()
      (let ((expression (read-config file)))
        (map const
             (eval-in-sandbox
              `(map (lambda (mirror) (mirror ,name ',algorithm ,hash))
                    (let () ,expression))
              #:bindings bindings)))))

(define (remote? url)
  (and (string? url)
       (not (string-index url #\nul))
       (memq (and=> (string->uri url) uri-scheme) '(http https ftp mirror))))

(match-lambda
  ((encoded methods mirrors content disarchive output item algorithm digest
            commit recursive tried trace)
   (let* ((url (call-with-input-string encoded read-data))
          (hash (base16-string->bytevector digest))
          (algo (string->symbol algorithm))
          (allowed (if (string-null? methods)
                       '(upstream content-addressed-mirrors internet-archive disarchive nar swh)
                       (call-with-input-string methods read-data))))
     (unless (and (list? allowed) (every symbol? allowed))
       (error "下载方式无效"))
     (parameterize ((%download-methods (if (string=? tried "1")
                                           (delq 'upstream allowed)
                                           allowed)))
       (if (string-null? commit)
           (begin
             (unless (every remote? (if (list? url) url (list url)))
               (error "只允许使用网络下载地址"))
             (url-fetch url output
                        #:print-build-trace? (string=? trace "1")
                        #:mirrors (read-config mirrors)
                        #:content-addressed-mirrors
                        (content-urls content (strip-store-file-name item) algo hash)
                        #:disarchive-mirrors (read-config disarchive)
                        #:hashes (list (cons algo hash))))
           (or (and (download-method-enabled? 'nar)
                    (download-nar item output))
               (and (download-method-enabled? 'swh)
                    (not (string=? recursive "#t"))
                    (or (swh-download-directory-by-nar-hash hash algo output)
                        (swh-download url commit output)))))))))
