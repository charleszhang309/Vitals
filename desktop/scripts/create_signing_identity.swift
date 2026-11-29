import CryptoKit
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

func enrollmentAccess(name: String) throws -> SecAccess {
    var codesign: SecTrustedApplication?
    try check(SecTrustedApplicationCreateFromPath("/usr/bin/codesign", &codesign), "Locate codesign")
    guard let codesign else { throw SigningError(detail: "Could not locate codesign.") }
    var current: SecTrustedApplication?
    try check(SecTrustedApplicationCreateFromPath(nil, &current), "Identify the enrollment process")
    guard let current else { throw SigningError(detail: "Could not identify the enrollment process.") }
    let signers = [codesign, current]
    var access: SecAccess?
    try check(SecAccessCreate(name as CFString, signers as CFArray, &access), "Create signing access")
    guard let access else { throw SigningError(detail: "Could not create signing access.") }
    var list: CFArray?
    try check(SecAccessCopyACLList(access, &list), "Read signing access rules")
    guard let entries = list as? [SecACL] else { throw SigningError(detail: "Signing access rules unavailable.") }
    let sign = kSecACLAuthorizationSign as String
    let export = [kSecACLAuthorizationExportClear as String, kSecACLAuthorizationExportWrapped as String]
    for entry in entries {
        let permissions = SecACLCopyAuthorizations(entry) as? [String] ?? []
        if permissions.contains(sign) {
            var applications: CFArray?
            var description: CFString?
            var prompt = SecKeychainPromptSelector()
            try check(SecACLCopyContents(entry, &applications, &description, &prompt), "Read the signing access")
            try check(SecACLSetContents(entry, signers as CFArray, name as CFString, prompt),
                      "Replace the default signer list")
            try check(SecACLUpdateAuthorizations(entry, [sign] as CFArray), "Limit the access rule to signing")
        } else if permissions.contains(where: export.contains) {
            try check(SecACLRemove(entry), "Remove the export rule")
        }
    }
    return access
}

func fingerprint(_ certificate: SecCertificate) -> String {
    Insecure.SHA1.hash(data: SecCertificateCopyData(certificate) as Data)
        .map { String(format: "%02X", $0) }.joined()
}

func createIdentity(keychain: SecKeychain, name: String) throws -> SecCertificate {
    let access = try enrollmentAccess(name: name)
    let privateAttributes: [CFString: Any] = [
        kSecAttrIsPermanent: true, kSecAttrLabel: name,
    ]
    let attributes: [CFString: Any] = [
        kSecAttrKeyType: kSecAttrKeyTypeRSA, kSecAttrKeySizeInBits: 3072,
        kSecUseKeychain: keychain, kSecAttrAccess: access,
        // The file-backed Keychain reads extractability from the top level.
        kSecAttrIsExtractable: false, kSecPrivateKeyAttrs: privateAttributes,
    ]
    var privateKey: SecKey?
    try check(SecKeyGeneratePair(attributes as CFDictionary, nil, &privateKey), "Generate the private key in the login keychain")
    guard let privateKey else { throw SigningError(detail: "The login keychain returned no private key reference.") }
    do {
        let certificate = try selfSignedCertificate(name: name, privateKey: privateKey)
        try restrictSigningAccess(privateKey: privateKey, name: name)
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

func findCertificate(keychain: SecKeychain, name: String, hash: String) throws -> SecCertificate {
    let query: [CFString: Any] = [
        kSecClass: kSecClassCertificate, kSecMatchSearchList: [keychain],
        kSecAttrLabel: name, kSecReturnRef: true, kSecMatchLimit: kSecMatchLimitAll,
    ]
    var result: CFTypeRef?
    try check(SecItemCopyMatching(query as CFDictionary, &result), "Look up the signing certificate")
    guard let certificates = result as? [SecCertificate],
          let certificate = certificates.first(where: { fingerprint($0) == hash }) else {
        throw SigningError(detail: "The selected signing certificate was unavailable.")
    }
    return certificate
}

func restrictSigningAccess(privateKey: SecKey, name: String) throws {
    var codesign: SecTrustedApplication?
    try check(SecTrustedApplicationCreateFromPath("/usr/bin/codesign", &codesign), "Locate codesign")
    guard let codesign else { throw SigningError(detail: "Could not locate codesign.") }
    let item = unsafeBitCast(privateKey, to: SecKeychainItem.self)
    var access: SecAccess?
    try check(SecKeychainItemCopyAccess(item, &access), "Read existing private key access")
    guard let access else { throw SigningError(detail: "Could not read private key access.") }
    var list: CFArray?
    try check(SecAccessCopyACLList(access, &list), "Read existing private key ACL entries")
    guard let entries = list as? [SecACL] else { throw SigningError(detail: "Signing access rules unavailable.") }
    let sign = kSecACLAuthorizationSign as String
    var found = false
    for entry in entries {
        let permissions = SecACLCopyAuthorizations(entry) as? [String] ?? []
        if !permissions.contains(sign) { continue }
        var applications: CFArray?
        var description: CFString?
        var prompt = SecKeychainPromptSelector()
        try check(SecACLCopyContents(entry, &applications, &description, &prompt), "Read signer ACL")
        try check(SecACLSetContents(entry, [codesign] as CFArray, name as CFString, prompt), "Remove enrollment process")
        try check(SecACLUpdateAuthorizations(entry, [sign] as CFArray), "Retain signing only")
        found = true
    }
    guard found else { throw SigningError(detail: "Could not find the existing signing rule.") }
    try check(SecKeychainItemSetAccess(item, access), "Restrict private key use to codesign")
}

func restrictIdentity(keychain: SecKeychain, name: String, hash: String) throws {
    let certificate = try findCertificate(keychain: keychain, name: name, hash: hash)
    var identity: SecIdentity?
    try check(SecIdentityCreateWithCertificate(keychain, certificate, &identity), "Locate the signing key")
    guard let identity else { throw SigningError(detail: "The selected identity was unavailable.") }
    var privateKey: SecKey?
    try check(SecIdentityCopyPrivateKey(identity, &privateKey), "Locate the private key reference")
    guard let privateKey else { throw SigningError(detail: "The selected key was unavailable.") }
    try restrictSigningAccess(privateKey: privateKey, name: name)
}

func trustIdentity(keychain: SecKeychain, name: String, hash: String) throws {
    let certificate = try findCertificate(keychain: keychain, name: name, hash: hash)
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
    let args = CommandLine.arguments
    var keychain: SecKeychain?
    try check(SecKeychainOpen(args[1], &keychain), "Open the login keychain")
    guard let keychain else { throw SigningError(detail: "Could not open the login keychain.") }
    if args.count == 3 {
        print(fingerprint(try createIdentity(keychain: keychain, name: args[2])))
    } else if args.count == 5 && args[4] == "--restrict" {
        try restrictIdentity(keychain: keychain, name: args[2], hash: args[3])
    } else {
        try trustIdentity(keychain: keychain, name: args[2], hash: args[3])
    }
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
