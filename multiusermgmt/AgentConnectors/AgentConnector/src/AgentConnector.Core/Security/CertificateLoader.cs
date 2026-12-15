using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using AgentConnector.Core.Config;

namespace AgentConnector.Core.Security;

public static class CertificateLoader
{
    /// <summary>Loads the device certificate (from the Windows store by thumbprint, or from PEM files).</summary>
    public static X509Certificate2 LoadClientCertificate(AgentConfig cfg)
    {
        if (!string.IsNullOrWhiteSpace(cfg.ClientCertificateThumbprint))
        {
            string thumb = cfg.ClientCertificateThumbprint.Replace(" ", "", StringComparison.Ordinal);
            using var store = new X509Store(StoreName.My, StoreLocation.CurrentUser);
            store.Open(OpenFlags.ReadOnly);
            var found = store.Certificates.Find(X509FindType.FindByThumbprint, thumb, validOnly: false);
            if (found.Count == 0)
            {
                throw new CryptographicException($"certificate {thumb} not found in CurrentUser\\My");
            }
            var cert = found[0];
            if (!cert.HasPrivateKey)
            {
                throw new CryptographicException($"certificate {thumb} has no private key");
            }
            return cert;
        }
        using var pem = X509Certificate2.CreateFromPemFile(cfg.ClientCertificate!, cfg.ClientKey);
        // Schannel/MsQuic cannot use an ephemeral (in-memory) key: re-import through
        // PKCS#12 so the key lives in a temporary key container (deleted on dispose).
        byte[] pfx = pem.Export(X509ContentType.Pkcs12);
        try
        {
            return new X509Certificate2(pfx, (string?)null, X509KeyStorageFlags.UserKeySet);
        }
        catch (CryptographicException)
        {
            // No usable user key store: e.g. a service account, or a network logon
            // (WinRM/SSH key auth) where DPAPI cannot unlock the user's master key.
            // The machine key store works when running elevated or as a service.
            return new X509Certificate2(pfx, (string?)null, X509KeyStorageFlags.MachineKeySet);
        }
    }

    /// <summary>Imports a PEM certificate + key into CurrentUser\My with a non-exportable key; returns the thumbprint.</summary>
    public static string ImportToStore(string certPem, string keyPem)
    {
        using var pem = X509Certificate2.CreateFromPemFile(certPem, keyPem);
        using var cert = new X509Certificate2(pem.Export(X509ContentType.Pkcs12), (string?)null,
            X509KeyStorageFlags.UserKeySet | X509KeyStorageFlags.PersistKeySet);
        using var store = new X509Store(StoreName.My, StoreLocation.CurrentUser);
        store.Open(OpenFlags.ReadWrite);
        store.Add(cert);
        return cert.Thumbprint;
    }

    public static X509Certificate2 LoadCa(string path) => X509Certificate2.CreateFromPem(File.ReadAllText(path));

    /// <summary>
    /// Validates the server certificate against the deployment CA only (not the
    /// Windows trust store), with the host name check done by the TLS stack.
    /// </summary>
    public static bool ValidateServer(X509Certificate2 ca, X509Certificate? certificate, SslPolicyErrors errors, out string reason)
    {
        reason = "";
        if (certificate is null || (errors & SslPolicyErrors.RemoteCertificateNotAvailable) != 0)
        {
            reason = "server sent no certificate";
            return false;
        }
        if ((errors & SslPolicyErrors.RemoteCertificateNameMismatch) != 0)
        {
            reason = "server certificate name does not match";
            return false;
        }
        using var leaf = new X509Certificate2(certificate);
        using var chain = new X509Chain();
        chain.ChainPolicy.TrustMode = X509ChainTrustMode.CustomRootTrust;
        chain.ChainPolicy.CustomTrustStore.Add(ca);
        chain.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
        chain.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1")); // serverAuth
        if (!chain.Build(leaf))
        {
            reason = "server certificate is not trusted: " +
                string.Join("; ", chain.ChainStatus.Select(s => s.StatusInformation.Trim()));
            return false;
        }
        return true;
    }

    public static string DeviceId(X509Certificate2 cert) => cert.GetNameInfo(X509NameType.SimpleName, forIssuer: false);
}
