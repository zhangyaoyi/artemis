import { provideHttpClient, withXhr } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';

import { DeviceInfo, ProbeResult, SystemReadinessReport } from '../core/models/system.model';
import { SystemService } from './system.service';

describe('SystemService readiness polling', () => {
  let service: SystemService;
  let http: HttpTestingController;

  const report = (timestamp: number): SystemReadinessReport => ({
    overall_ready: true,
    blocker_count: 3,
    passed_blocker_count: 3,
    probes: [],
    active_device: null,
    os_type: 'windows',
    timestamp
  });

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        SystemService,
        provideHttpClient(withXhr()),
        provideHttpClientTesting()
      ]
    });
    service = TestBed.inject(SystemService);
    http = TestBed.inject(HttpTestingController);
    service.stopAutoPolling();
  });

  afterEach(() => http.verify());

  it('shares one HTTP request across overlapping readiness callers', () => {
    let firstTimestamp = 0;
    let secondTimestamp = 0;

    service.fetchReadiness().subscribe(value => firstTimestamp = value.timestamp);
    service.fetchReadiness(true).subscribe(value => secondTimestamp = value.timestamp);

    const request = http.expectOne('/api/system/readiness');
    request.flush(report(10));

    expect(firstTimestamp).toBe(10);
    expect(secondTimestamp).toBe(10);
    expect(service.readinessReport()?.timestamp).toBe(10);
    expect(service.isLoading()).toBeFalse();
  });

  it('does not let an older snapshot replace a newer report', () => {
    service.fetchReadiness().subscribe();
    http.expectOne('/api/system/readiness').flush(report(20));

    service.fetchReadiness().subscribe();
    http.expectOne('/api/system/readiness').flush(report(10));

    expect(service.readinessReport()?.timestamp).toBe(20);
  });

  it('requests a forced backend refresh for a manual re-check', () => {
    service.fetchReadiness(false, true).subscribe();

    const request = http.expectOne(req =>
      req.url === '/api/system/readiness' && req.params.get('force') === 'true'
    );
    expect(request.request.params.get('force')).toBe('true');
    request.flush(report(30));
  });

  it('loads the active ADB server endpoint', () => {
    service.fetchAdbServerStatus().subscribe();

    const request = http.expectOne('/api/system/adb/server');
    request.flush({
      endpoint: {
        host: '127.0.0.1',
        port: 5038,
        socket: 'tcp:127.0.0.1:5038',
        mode: 'remote',
        is_local_default: false
      }
    });

    expect(service.isRemoteAdbServer()).toBeTrue();
    expect(service.adbServerStatus()?.endpoint.port).toBe(5038);
  });

  it('activates an ADB server endpoint and applies its readiness report', () => {
    service.connectAdbServer('127.0.0.1', 5038, true).subscribe();

    const request = http.expectOne('/api/system/adb/server/connect');
    expect(request.request.body).toEqual({
      host: '127.0.0.1',
      port: 5038,
      persist: true
    });
    request.flush({
      connection_result: {
        success: true,
        message: 'Connected.',
        endpoint: {
          host: '127.0.0.1',
          port: 5038,
          socket: 'tcp:127.0.0.1:5038',
          mode: 'remote',
          is_local_default: false
        },
        devices: []
      },
      report: report(40)
    });

    expect(service.isRemoteAdbServer()).toBeTrue();
    expect(service.readinessReport()?.timestamp).toBe(40);
  });

  it('probes an ADB server without changing the active endpoint', () => {
    service.probeAdbServer('127.0.0.1', 5038).subscribe();

    const request = http.expectOne('/api/system/adb/server/probe');
    expect(request.request.body).toEqual({
      host: '127.0.0.1',
      port: 5038,
      persist: false
    });
    request.flush({
      connection_result: {
        success: true,
        message: 'Endpoint is reachable.',
        endpoint: {
          host: '127.0.0.1',
          port: 5038,
          socket: 'tcp:127.0.0.1:5038',
          identity: 'tcp:127.0.0.1:5038',
          mode: 'remote',
          is_local_default: false
        },
        devices: []
      }
    });

    expect(service.adbServerStatus()).toBeNull();
  });

  it('restores the standard local ADB server explicitly', () => {
    service.useLocalAdbServer(true).subscribe();

    const request = http.expectOne(req =>
      req.url === '/api/system/adb/server/local' && req.params.get('persist') === 'true'
    );
    request.flush({
      connection_result: {
        success: true,
        message: 'Using local ADB.',
        endpoint: {
          host: '127.0.0.1',
          port: 5037,
          socket: 'tcp:127.0.0.1:5037',
          mode: 'local',
          is_local_default: true
        },
        devices: []
      },
      report: report(50)
    });

    expect(service.isRemoteAdbServer()).toBeFalse();
    expect(service.adbServerStatus()?.endpoint.port).toBe(5037);
  });

  it('passes a custom base URL through when saving an API key', () => {
    service.updateApiKey('openai', 'sk-deepseek-test-key', true, 'https://api.deepseek.com/v1').subscribe();

    const req = http.expectOne('/api/system/credentials');
    expect(req.request.body).toEqual({
      provider: 'openai',
      api_key: 'sk-deepseek-test-key',
      persist_to_env: true,
      base_url: 'https://api.deepseek.com/v1'
    });
    req.flush({ status: 'success' });

    http.expectOne('/api/system/model-config-env').flush({
      status: 'success', message: 'ok', default_model: {}
    });
  });

  it('saves the default model provider/model/base URL', () => {
    let result: any;
    service.saveDefaultModel('openai', 'deepseek-chat', 'https://api.deepseek.com/v1')
      .subscribe(res => result = res);

    const req = http.expectOne('/api/system/model-config-env');
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({
      provider: 'openai',
      model: 'deepseek-chat',
      api_base: 'https://api.deepseek.com/v1'
    });
    req.flush({
      status: 'success',
      message: 'Default model set to openai/deepseek-chat.',
      default_model: { provider: 'openai', model: 'deepseek-chat', api_base: 'https://api.deepseek.com/v1' }
    });

    expect(result.status).toBe('success');
  });

  it('refreshes model config env after saving the default model', () => {
    service.saveDefaultModel('anthropic', 'claude-3-7-sonnet', null).subscribe();
    http.expectOne('/api/system/model-config-env').flush({
      status: 'success',
      message: 'ok',
      default_model: { provider: 'anthropic', model: 'claude-3-7-sonnet' }
    });

    // saveDefaultModel triggers a GET refresh of the same URL, same as updateApiKey does.
    http.expectOne('/api/system/model-config-env');
  });

  describe('booting devices', () => {
    const loadReportWithBootingDevice = (device: DeviceInfo): void => {
      const bootingProbe: ProbeResult = {
        id: 'android_adb',
        category: 'device',
        title: 'Device / Emulator Connected',
        status: 'warn',
        is_blocker: true,
        summary: 'Device Booting',
        description: 'Device is booting.',
        metadata: { devices: [device] },
        actions: []
      };

      service.fetchReadiness().subscribe();
      http.expectOne('/api/system/readiness').flush({ ...report(10), probes: [bootingProbe] });
    };

    it('hands a booting emulator to the emulator launch tracker', () => {
      loadReportWithBootingDevice({ serial: 'emulator-5554', state: 'offline', is_emulator: true } as DeviceInfo);

      expect(service.isEmulatorBooting()).toBeTrue();
      expect(service.isPhysicalDeviceBooting()).toBeFalse();
    });

    it('does not present a booting phone as an emulator launch', () => {
      loadReportWithBootingDevice({ serial: 'phone-1', state: 'offline', is_emulator: false } as DeviceInfo);

      expect(service.isEmulatorBooting()).toBeFalse();
      expect(service.isPhysicalDeviceBooting()).toBeTrue();
    });
  });
});
