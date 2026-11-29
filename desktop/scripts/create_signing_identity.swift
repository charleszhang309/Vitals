import Foundation
import Security

struct SigningError: LocalizedError {
    let detail: String
    var errorDescription: String? { detail }
}

func check(_ status: OSStatus, _ action: String) throws {
    guard status == errSecSuccess else {
        let detail = SecCopyErrorMessageString(status, nil) as String? ?? String(status)
        throw SigningError(detail: "\(action): \(detail)")
    }
}

// This certificate is small enough for two-byte DER lengths.
func der(_ tag: UInt8, _ contents: Data) -> Data {
    let count = contents.count
    let length: [UInt8]
    switch count {
    case 0..<128: length = [UInt8(count)]
    case 128..<256: length = [0x81, UInt8(count)]
    default: length = [0x82, UInt8(count >> 8), UInt8(count & 0xff)]
    }
    return Data([tag] + length) + contents
}

func sequence(_ fields: Data...) -> Data { der(0x30, fields.reduce(Data(), +)) }
func oid(_ bytes: UInt8...) -> Data { der(0x06, Data(bytes)) }
func bitString(_ bytes: Data, unusedBits: UInt8 = 0) -> Data { der(0x03, Data([unusedBits]) + bytes) }

func certificateTime(_ date: Date) -> Data {
    let format = DateFormatter()
    format.locale = Locale(identifier: "en_US_POSIX")
    format.timeZone = TimeZone(secondsFromGMT: 0)
    format.dateFormat = "yyyyMMddHHmmss'Z'"
    let value = format.string(from: date)
    if value.prefix(4) < "2050" {
        return der(0x17, Data(value.dropFirst(2).utf8))
    }
    return der(0x18, Data(value.utf8))
}

func extensionValue(_ identifier: Data, _ value: Data) -> Data {
    sequence(identifier, der(0x01, Data([0xff])), der(0x04, value))
}

func selfSignedCertificate(name: String, privateKey: SecKey) throws -> SecCertificate {
    var error: Unmanaged<CFError>?
    guard let key = SecKeyCopyPublicKey(privateKey),
          let publicKey = SecKeyCopyExternalRepresentation(key, &error) else {
        throw SigningError(detail: "Could not read the public key.")
    }
    let null = der(0x05, Data())
    let sha256RSA = sequence(oid(0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 1, 1, 11), null)
    let rsa = sequence(oid(0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 1, 1, 1), null)
    let subject = sequence(der(0x31, sequence(oid(0x55, 4, 3), der(0x0c, Data(name.utf8)))))
    var serial = withUnsafeBytes(of: UUID().uuid) { Data($0) }
    serial[0] |= 0x80
    serial.insert(0, at: 0)
    let start = Date().addingTimeInterval(-300)
    let end = Calendar(identifier: .gregorian).date(byAdding: .year, value: 10, to: start)!
    let extensions = sequence(
        extensionValue(oid(0x55, 0x1d, 19), sequence()), // Basic constraints: end entity.
        extensionValue(oid(0x55, 0x1d, 15), bitString(Data([0x80]), unusedBits: 7)),
        extensionValue(oid(0x55, 0x1d, 37), sequence(oid(0x2b, 6, 1, 5, 5, 7, 3, 3)))
    )
    let body = sequence(
        der(0xa0, der(0x02, Data([2]))), der(0x02, serial), sha256RSA, subject,
        sequence(certificateTime(start), certificateTime(end)), subject,
        sequence(rsa, bitString(publicKey as Data)), der(0xa3, extensions)
    )
    guard let signature = SecKeyCreateSignature(privateKey, .rsaSignatureMessagePKCS1v15SHA256,
                                                body as CFData, &error) else {
        throw SigningError(detail: "Could not self-sign the certificate.")
    }
    guard let cert = SecCertificateCreateWithData(nil, sequence(body, sha256RSA, bitString(signature as Data)) as CFData) else {
        throw SigningError(detail: "Could not parse the generated certificate.")
    }
    return cert
}

func createIdentity(keychain: SecKeychain, name: String) throws -> SecCertificate {
    var codesign: SecTrustedApplication?
    try check(SecTrustedApplicationCreateFromPath("/usr/bin/codesign", &codesign), "Locate codesign")
    guard let codesign else { throw SigningError(detail: "Could not locate codesign.") }
    var access: SecAccess?
    try check(SecAccessCreate(name as CFString, [codesign] as CFArray, &access), "Set signing key access")
    guard let access else { throw SigningError(detail: "Could not set signing key access.") }
    let privateAttributes: [CFString: Any] = [
        kSecUseKeychain: keychain, kSecAttrIsPermanent: true, kSecAttrLabel: name,
        kSecAttrIsExtractable: false, kSecAttrAccess: access,
    ]
    let attributes: [CFString: Any] = [
        kSecAttrKeyType: kSecAttrKeyTypeRSA, kSecAttrKeySizeInBits: 3072,
        kSecUseKeychain: keychain, kSecPrivateKeyAttrs: privateAttributes,
    ]
    var error: Unmanaged<CFError>?
    guard let privateKey = SecKeyCreateRandomKey(attributes as CFDictionary, &error) else {
        let detail = error?.takeRetainedValue().localizedDescription ?? "unknown error"
        throw SigningError(detail: "Could not generate the key in the login keychain: \(detail)")
    }
    do {
        let certificate = try selfSignedCertificate(name: name, privateKey: privateKey)
        let cert: [CFString: Any] = [kSecValueRef: certificate, kSecUseKeychain: keychain]
        try check(SecItemAdd(cert as CFDictionary, nil), "Store the signing certificate")
        return certificate
    } catch {
        let savedKey: [CFString: Any] = [
            kSecClass: kSecClassKey, kSecMatchSearchList: [keychain], kSecValueRef: privateKey,
        ]
        SecItemDelete(savedKey as CFDictionary)
        throw error
    }
}

func setupIdentity(keychain: SecKeychain, name: String) throws {
    let query: [CFString: Any] = [
        kSecClass: kSecClassCertificate, kSecMatchSearchList: [keychain],
        kSecAttrLabel: name, kSecReturnRef: true,
    ]
    var result: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &result)
    let certificate: SecCertificate
    if status == errSecItemNotFound {
        certificate = try createIdentity(keychain: keychain, name: name)
    } else {
        try check(status, "Look up the signing certificate")
        certificate = result as! SecCertificate
        var identity: SecIdentity?
        try check(SecIdentityCreateWithCertificate(keychain, certificate, &identity),
                  "The existing certificate needs its original private key")
    }
    guard let policy = SecPolicyCreateWithProperties(kSecPolicyAppleCodeSigning, nil) else {
        throw SigningError(detail: "Could not create the code signing trust policy.")
    }
    let trust: [String: Any] = [
        "kSecTrustSettingsPolicy": policy,
        "kSecTrustSettingsResult": SecTrustSettingsResult.trustRoot.rawValue,
    ]
    try check(SecTrustSettingsSetTrustSettings(certificate, .user, trust as CFDictionary),
              "Trust the certificate for code signing in the current user account")
}

do {
    var keychain: SecKeychain?
    try check(SecKeychainOpen(CommandLine.arguments[1], &keychain), "Open the login keychain")
    guard let keychain else { throw SigningError(detail: "Could not open the login keychain.") }
    try setupIdentity(keychain: keychain, name: CommandLine.arguments[2])
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
