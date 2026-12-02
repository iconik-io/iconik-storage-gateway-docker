# CA certificates

Put the CA certificate of a private CA here when the certificate of the S3 server is signed by one,
or the certificate itself when it is self-signed: PEM or DER, named `*.crt`, `*.pem`, `*.cer` or
`*.der`. The gateway and the setup then trust it, and the setup turns on `use-system-trust-store`
in the config.ini. Run the setup again after adding one.
