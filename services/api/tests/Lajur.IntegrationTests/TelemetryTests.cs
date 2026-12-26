using System.Collections.Concurrent;
using System.Diagnostics;
using Lajur.Api.Telemetry;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using OpenTelemetry;
using OpenTelemetry.Trace;

namespace Lajur.IntegrationTests;

public sealed class TelemetryTests
{
    [Fact]
    public void Telemetry_is_not_registered_without_an_endpoint()
    {
        using var factory = new LajurApiFactory();

        Assert.Null(factory.Services.GetService<TracerProvider>());
    }

    [Fact]
    public async Task Request_span_is_exported_without_identifying_attributes()
    {
        // Activity listeners are process-wide, so this host also exports requests served by the
        // factories of test classes running in parallel. A caller-supplied trace ID marks our own.
        var traceId = ActivityTraceId.CreateRandom();
        var exported = new ConcurrentQueue<Activity>();
        using var factory = new LajurApiFactory().WithWebHostBuilder(builder =>
        {
            // Discard port: OTLP export fails fast; spans are asserted through QueueExporter.
            builder.UseSetting("Lajur:Telemetry:OtlpEndpoint", "http://127.0.0.1:9");
            builder.ConfigureTestServices(services =>
                services.ConfigureOpenTelemetryTracerProvider(tracing =>
                    tracing.AddProcessor(new SimpleActivityExportProcessor(new QueueExporter(exported)))));
        });
        using var client = factory.CreateClient();
        client.DefaultRequestHeaders.UserAgent.ParseAdd("LajurTelemetryTest/1.0");
        client.DefaultRequestHeaders.Add("traceparent", $"00-{traceId}-{ActivitySpanId.CreateRandom()}-01");

        using var health = await client.GetAsync("/health/live");
        using var response = await client.GetAsync("/api/v1/auth/registration?invite=secret-value");

        var span = await WaitForServerSpanAsync(exported, traceId, factory.Services);
        Assert.Equal("GET api/v1/auth/registration", span.DisplayName);
        Assert.DoesNotContain(OwnSpans(exported, traceId), activity => activity.DisplayName.Contains("health", StringComparison.OrdinalIgnoreCase));
        Assert.DoesNotContain(span.TagObjects, tag => TelemetryRedactionProcessor.IsRedacted(tag.Key));
        Assert.DoesNotContain(
            span.TagObjects,
            tag => tag.Value?.ToString()?.Contains("secret-value", StringComparison.Ordinal) == true);
        Assert.Equal("api/v1/auth/registration", span.GetTagItem("http.route"));
        Assert.Equal("delta", factory.Services.GetRequiredService<IConfiguration>()[LajurTelemetry.TemporalityPreferenceKey]);
    }

    [Fact]
    public void Delta_temporality_is_the_default_but_host_setting_wins()
    {
        var unset = new ConfigurationManager();
        LajurTelemetry.PreferDeltaTemporality(unset);
        Assert.Equal("delta", unset[LajurTelemetry.TemporalityPreferenceKey]);

        var explicitSetting = new ConfigurationManager();
        explicitSetting[LajurTelemetry.TemporalityPreferenceKey] = "cumulative";
        LajurTelemetry.PreferDeltaTemporality(explicitSetting);
        Assert.Equal("cumulative", explicitSetting[LajurTelemetry.TemporalityPreferenceKey]);
    }

    [Fact]
    public void Entity_framework_command_text_is_not_logged_at_information()
    {
        using var factory = new LajurApiFactory();
        var loggers = factory.Services.GetRequiredService<ILoggerFactory>();

        Assert.False(loggers.CreateLogger("Microsoft.EntityFrameworkCore.Database.Command").IsEnabled(LogLevel.Information));
        Assert.True(loggers.CreateLogger("Microsoft.EntityFrameworkCore.Database.Command").IsEnabled(LogLevel.Warning));
        Assert.True(loggers.CreateLogger("Lajur.Infrastructure.Finance.WorkbookFinanceService").IsEnabled(LogLevel.Information));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    public void Empty_endpoint_disables_telemetry(string? value) =>
        Assert.Null(LajurTelemetry.ParseEndpoint(value));

    [Theory]
    [InlineData("http://otel-gateway:4318")]
    [InlineData("https://otel.example.test")]
    public void Absolute_http_endpoint_is_accepted(string value) =>
        Assert.Equal(new Uri(value), LajurTelemetry.ParseEndpoint(value));

    [Theory]
    [InlineData("otel-gateway:4318")]
    [InlineData("ftp://otel.example.test")]
    [InlineData("https://user:pass@otel.example.test")]
    [InlineData("https://otel.example.test/?token=abc")]
    public void Malformed_endpoint_fails_without_echoing_the_value(string value)
    {
        var exception = Assert.Throws<InvalidOperationException>(() => LajurTelemetry.ParseEndpoint(value));
        Assert.DoesNotContain(value, exception.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("client.address", true)]
    [InlineData("url.query", true)]
    [InlineData("user_agent.original", true)]
    [InlineData("enduser.id", true)]
    [InlineData("http.request.header.authorization", true)]
    [InlineData("http.route", false)]
    [InlineData("http.response.status_code", false)]
    [InlineData("url.path", false)]
    public void Redaction_list_covers_identifying_attributes(string key, bool redacted) =>
        Assert.Equal(redacted, TelemetryRedactionProcessor.IsRedacted(key));

    [Theory]
    [InlineData("/health/ready", true)]
    [InlineData("/css/site.css", true)]
    [InlineData("/favicon.ico", true)]
    [InlineData("/api/v1/workbooks", false)]
    [InlineData("/buku", false)]
    public void Health_and_static_paths_are_not_traced(string path, bool excluded) =>
        Assert.Equal(excluded, LajurTelemetry.IsExcludedPath(new PathString(path)));

    private static IEnumerable<Activity> OwnSpans(ConcurrentQueue<Activity> exported, ActivityTraceId traceId) =>
        exported.Where(activity => activity.TraceId == traceId);

    private static async Task<Activity> WaitForServerSpanAsync(
        ConcurrentQueue<Activity> exported,
        ActivityTraceId traceId,
        IServiceProvider services)
    {
        // The server span ends after the response is handed to the client; wait briefly for it.
        var deadline = DateTime.UtcNow.AddSeconds(5);
        while (true)
        {
            services.GetRequiredService<TracerProvider>().ForceFlush();
            var span = OwnSpans(exported, traceId).FirstOrDefault(activity => activity.Kind == ActivityKind.Server);
            if (span is not null)
            {
                return span;
            }

            if (DateTime.UtcNow > deadline)
            {
                throw new TimeoutException("No server span was exported.");
            }

            await Task.Delay(50);
        }
    }

    /// <summary>
    /// The in-memory exporter appends to a plain collection without a lock readers can share,
    /// so other hosts' requests could change it while an assertion enumerates it.
    /// </summary>
    private sealed class QueueExporter(ConcurrentQueue<Activity> exported) : BaseExporter<Activity>
    {
        public override ExportResult Export(in Batch<Activity> batch)
        {
            foreach (var activity in batch)
            {
                exported.Enqueue(activity);
            }

            return ExportResult.Success;
        }
    }
}
