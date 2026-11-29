// Inspect login-keychain identities without requesting private key bytes.
#include <CommonCrypto/CommonDigest.h>
#include <Security/Security.h>
#include <Security/cssmtype.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

static bool is_codesign(SecTrustedApplicationRef app) {
    static const char path[] = "/usr/bin/codesign";
    CFDataRef data = NULL;
    if (SecTrustedApplicationCopyData(app, &data) != errSecSuccess || !data) return false;
    CFIndex size = CFDataGetLength(data);
    const UInt8 *bytes = CFDataGetBytePtr(data);
    bool match = size >= (CFIndex)sizeof(path) - 1 &&
        memcmp(bytes, path, sizeof(path) - 1) == 0 &&
        (size == (CFIndex)sizeof(path) - 1 || bytes[sizeof(path) - 1] == 0);
    CFRelease(data);
    return match;
}

static bool codesign_only(SecKeyRef key) {
    SecAccessRef access = NULL;
    if (SecKeychainItemCopyAccess((SecKeychainItemRef)key, &access) != errSecSuccess || !access) return false;
    CFArrayRef entries = NULL;
    OSStatus status = SecAccessCopyACLList(access, &entries);
    CFRelease(access);
    if (status != errSecSuccess || !entries) return false;
    bool found = false;
    bool valid = true;
    for (CFIndex i = 0; i < CFArrayGetCount(entries); i++) {
        SecACLRef entry = (SecACLRef)CFArrayGetValueAtIndex(entries, i);
        CFArrayRef tags = SecACLCopyAuthorizations(entry);
        if (!tags) {
            valid = false;
            break;
        }
        CFRange all = CFRangeMake(0, CFArrayGetCount(tags));
        bool signs = CFArrayContainsValue(tags, all, kSecACLAuthorizationSign);
        bool exports = CFArrayContainsValue(tags, all, kSecACLAuthorizationExportClear) ||
                       CFArrayContainsValue(tags, all, kSecACLAuthorizationExportWrapped);
        CFRelease(tags);
        if (exports) { valid = false; break; }
        if (!signs) continue;
        CFArrayRef apps = NULL;
        CFStringRef description = NULL;
        SecKeychainPromptSelector prompt = 0;
        status = SecACLCopyContents(entry, &apps, &description, &prompt);
        valid = status == errSecSuccess && apps && CFArrayGetCount(apps) == 1 &&
            is_codesign((SecTrustedApplicationRef)CFArrayGetValueAtIndex(apps, 0));
        if (description) CFRelease(description);
        if (apps) CFRelease(apps);
        if (!valid) break;
        found = true;
    }
    CFRelease(entries);
    return valid && found;
}

static bool public_name_matches(SecCertificateRef certificate) {
    static const UInt8 expected[] = "\x30\x1f\x31\x1d\x30\x1b\x06\x03\x55\x04\x03\x0c\x14"
                                    "Vitals Local Signing";
    CFDataRef subject = SecCertificateCopyNormalizedSubjectSequence(certificate);
    CFDataRef issuer = SecCertificateCopyNormalizedIssuerSequence(certificate);
    bool matches = subject && issuer && CFEqual(subject, issuer) &&
        CFDataGetLength(subject) == sizeof(expected) - 1 &&
        memcmp(CFDataGetBytePtr(subject), expected, sizeof(expected) - 1) == 0;
    if (subject) CFRelease(subject);
    if (issuer) CFRelease(issuer);
    if (!matches) return false;
    const void *oids[] = {kSecOIDSubjectAltName, kSecOIDIssuerAltName};
    CFArrayRef fields = CFArrayCreate(NULL, oids, 2, &kCFTypeArrayCallBacks);
    CFDictionaryRef values = SecCertificateCopyValues(certificate, fields, NULL);
    CFRelease(fields);
    matches = values && CFDictionaryGetCount(values) == 0;
    if (values) CFRelease(values);
    return matches;
}

static bool protected_signer(SecIdentityRef identity, bool allow_unrestricted) {
    SecKeyRef key = NULL;
    if (SecIdentityCopyPrivateKey(identity, &key) != errSecSuccess || !key) return false;
    const CSSM_KEY *reference = NULL;
    // Only inspect the KeyHeader flags; do not use KeyData or export the key.
    bool valid = SecKeyGetCSSMKey(key, &reference) == errSecSuccess && reference &&
        (reference->KeyHeader.KeyAttr & CSSM_KEYATTR_PERMANENT) &&
        (reference->KeyHeader.KeyAttr & CSSM_KEYATTR_NEVER_EXTRACTABLE) &&
        !(reference->KeyHeader.KeyAttr & CSSM_KEYATTR_EXTRACTABLE) &&
        (allow_unrestricted ? !codesign_only(key) : codesign_only(key));
    CFRelease(key);
    return valid;
}

int main(int argc, const char **argv) {
    SecKeychainRef keychain = NULL;
    if (argc < 2 || argc > 3 || SecKeychainOpen(argv[1], &keychain) != errSecSuccess || !keychain) return 1;
    bool allow_unrestricted = argc == 3 && strcmp(argv[2], "--needs-restriction") == 0;
    const void *items[] = {keychain};
    CFArrayRef search = CFArrayCreate(NULL, items, 1, &kCFTypeArrayCallBacks);
    const void *keys[] = {kSecClass, kSecMatchSearchList, kSecReturnRef, kSecMatchLimit};
    const void *values[] = {kSecClassIdentity, search, kCFBooleanTrue, kSecMatchLimitAll};
    CFDictionaryRef query = CFDictionaryCreate(NULL, keys, values, 4,
        &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFTypeRef found = NULL;
    OSStatus status = SecItemCopyMatching(query, &found);
    CFRelease(query);
    CFRelease(search);
    CFRelease(keychain);
    if (status == errSecItemNotFound) return 0;
    if (status != errSecSuccess || !found || CFGetTypeID(found) != CFArrayGetTypeID()) return 1;
    CFArrayRef identities = found;
    for (CFIndex i = 0; i < CFArrayGetCount(identities); i++) {
        SecIdentityRef identity = (SecIdentityRef)CFArrayGetValueAtIndex(identities, i);
        SecCertificateRef certificate = NULL;
        if (SecIdentityCopyCertificate(identity, &certificate) != errSecSuccess || !certificate) continue;
        CFStringRef name = NULL;
        if (SecCertificateCopyCommonName(certificate, &name) == errSecSuccess && name &&
            CFEqual(name, CFSTR("Vitals Local Signing")) && public_name_matches(certificate) &&
            protected_signer(identity, allow_unrestricted)) {
            CFDataRef data = SecCertificateCopyData(certificate);
            unsigned char hash[CC_SHA1_DIGEST_LENGTH];
            CC_SHA1(CFDataGetBytePtr(data), (CC_LONG)CFDataGetLength(data), hash);
            for (size_t i = 0; i < sizeof(hash); i++) printf("%02X", hash[i]);
            putchar('\n');
            CFRelease(data);
        }
        if (name) CFRelease(name);
        CFRelease(certificate);
    }
    CFRelease(identities);
    return 0;
}
