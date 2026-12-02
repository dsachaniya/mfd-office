# pg_dump 16, age and the AWS CLI, for backup.sh and restore-check.sh (openssl for key-check.sh).
# pg_dump must be at least the server's major version: keep this on 16 while RDS is on 16.
FROM postgres:16-alpine
RUN apk add --no-cache bash age aws-cli coreutils openssl
COPY backup.sh restore-check.sh key-check.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/backup.sh /usr/local/bin/restore-check.sh /usr/local/bin/key-check.sh
# initdb (restore-check's throwaway server) refuses to run as root
USER postgres
WORKDIR /tmp
ENTRYPOINT []
CMD ["backup.sh"]
