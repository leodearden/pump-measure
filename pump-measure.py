#!/usr/bin/env python
import statistics

import serial, io, re, itertools, glob, csv, math, datetime, argparse, os, logging, sys, socket
from numpy.ma.extras import average
from printrun.printcore import printcore
from time import sleep, time
import time
from datetime import datetime as dt
from types import MethodType

log = logging.getLogger('pm')
log.setLevel(logging.DEBUG)

def read_all(sio, ser, at_least_one=False):
    read = []
    keepNextLine = True
    while ser.inWaiting() or (at_least_one and not read):
        try: 
            line = sio.readline()
            if keepNextLine:
                read.append(line)
            else:
                log.debug('Discarding potentially corrupt or incomplete line ({})'.format(line))
                keepNextLine = True
        except TypeError as e:
            log.warn('Caught TypeError ({}) when trying to read from top pan balance. Draining raw input and discarding next line.'.format(str(e)))
            drained = ser.read(100000)
            log.debug('Drained {} raw characters ({}).'.format(len(drained), drained))
            keepNextLine = False
    return read


def drain(sio, ser, at_least_one=False):
    read = read_all(sio, ser, at_least_one)
    return read


def parse_weight(reading):
    match = re.search(r'([0-9.]+)g', reading, re.DOTALL)
    if match:
        return float(match.group(1))
    else:
        return None


def read_weights(sio, ser):
    while True:
        try:
            log.debug('about to read from balance...')
            readings = read_all(sio, ser, at_least_one=True)
            log.debug('{} read from balance: {}'.format(dt.utcnow().isoformat(), readings))
            values = []
            for reading in readings:
                weight = parse_weight(reading)
                if weight:
                    values.append(weight)
                else:
                    log.warning("couldn't parse printer message: '{}'".format(reading))
            return min(values), max(values)
        except serial.SerialException as e:
            log.info('SerialException on read ({}). Trying again.'.format(e))
            continue


def read_weight(sio, ser):
    drained = drain(sio, ser, at_least_one=True)
    sleep(0.1)
    readings = read_all(sio, ser, at_least_one=True)
    assert readings
    weight = parse_weight(readings[-1])
    # log.debug(f'read_weight: weight={weight} (readings={readings}, drained={drained})')
    return weight


def set_to_weight(sio, ser, pump, target, wait, mass_per_rev, rate, eps=0.5):
    assert target > 0
    initial_error = read_weight(sio, ser) - target
    min_duration_s = 60 * abs(initial_error / (rate * mass_per_rev))  + wait
    log.debug(f'set_to_weight: target = {target}, initial error = {initial_error}, duration >= {min_duration_s:.3f}s')
    final_error = set_to_weight_iterated(
    # final_error=set_to_weight_feedback(
        initial_error=initial_error,
        mass_per_rev=mass_per_rev,
        pump=pump,
        rate=rate,
        ser=ser,
        sio=sio,
        target=target,
        wait=wait,
        eps=eps,
    )
    log.debug(f'set_to_weight: final error = {final_error}')
    return final_error


def set_to_weight_feedback(initial_error, mass_per_rev, sio, ser, pump, target, rate, wait, eps):
    residual_error = initial_error
    mass_p = 0.8
    mass_per_rev_p = 0.5
    i = 0
    converging = True
    while math.fabs(residual_error) > eps and converging and i < 15:
        target_delta = -mass_p * initial_error
        revs = target_delta / mass_per_rev
        turn_pump(pump, rate, revs, wait)
        residual_error = read_weight(sio, ser) - target
        if abs(residual_error) > abs(initial_error):
            converging = False
        actual_delta = residual_error - initial_error
        actual_mass_per_rev = actual_delta / revs
        mass_per_rev = actual_mass_per_rev * mass_per_rev_p + mass_per_rev * (1 - mass_per_rev_p)
        log.debug(f'set_to_weight_feedback: residual_error={residual_error}, target_delta={target_delta}, actual_delta={actual_delta}, actual_mass_per_rev={actual_mass_per_rev}, mass_per_rev={mass_per_rev}, i={i}, converging={converging}')
        initial_error = residual_error
        i += 1
    return residual_error


def turn_pump(pump, rate, revs, wait):
    printer.send(f'G0 {pump}{revs} F{rate}')
    sleep_time_s = 60 * math.fabs(revs) / rate + wait
    # log.debug('turn_pump: about to sleep for {}s'.format(sleep_time_s))
    time.sleep(sleep_time_s)


def set_to_weight_iterated(initial_error, mass_per_rev, eps, **kwargs):
    residual_error = initial_error
    p = 1
    for _ in range(4):
        if math.fabs(residual_error) < eps:
            break
        residual_error = set_to_weight_immediate(
            initial_error=residual_error,
            mass_per_rev=(mass_per_rev / p),
            **kwargs)
    return residual_error


def set_to_weight_immediate(initial_error, mass_per_rev, pump, rate, ser, sio, target, wait):
    revs = - initial_error / mass_per_rev
    turn_pump(pump, rate, revs, wait)
    residual_error = read_weight(sio, ser) - target
    # log.debug(f"set_to_weight_immediate: residual error = {residual_error}")
    return residual_error


def calibrate_wait(ser, sio, pump, rate, mass_per_rev):
    wait_time_safety_ratio = 1.25
    mass_impulse = 20
    revs = mass_impulse / mass_per_rev
    settling_times = []
    max_delta_increase_ratio = 1.1
    # reading must settle to within this much of measured approximate seepage
    max_absolute_settling_error = 2e-3
    seepage_readings = 100
    for _ in range(10):
        settling_deltas = measure_settling_deltas(pump=pump,
                                                  rate=rate,
                                                  ser=ser,
                                                  sio=sio,
                                                  revs=revs)
        approx_seepage_per_reading = statistics.mean(
            [delta for delta, _ in settling_deltas[-seepage_readings:]])
        seepage_sample_duration = (settling_deltas[-1][1] - settling_deltas[0][1]) / 1e9
        total_seepage = sum(delta for delta, _ in settling_deltas[-seepage_readings:])
        log.debug(f'Seepage approximation: {approx_seepage_per_reading}g/reading ({total_seepage / seepage_sample_duration}g/s)')
        for i, (delta, wait_ns) in enumerate(reversed(settling_deltas)):
            if delta != 0:
                settling_delta = delta - approx_seepage_per_reading
                if abs(settling_delta) > max_absolute_settling_error:
                    settling_times.append(wait_ns)
                    log.debug(f'Measured settling time: {wait_ns / 1e9}s (measurement {len(settling_deltas) - i}).')
                    break
        revs *= -1
    wait_time_s = wait_time_safety_ratio * max(settling_times) / 1e9
    log.info(f'Wait calibration complete: suggested wait = {wait_time_s}s (from: {[t / 1e9 for t in settling_times]}).')
    return wait_time_s



def measure_settling_deltas(pump, rate, ser, sio, revs):
    max_wait_time_ns = 30e9
    old_mass = read_weight(sio, ser)
    turn_pump(pump, rate, revs, wait=0)
    start_time = time.time_ns()
    wait_so_far_ns = 0
    deltas = []
    while wait_so_far_ns < max_wait_time_ns:
        mass = read_weight(sio, ser)
        now = time.time_ns()
        wait_so_far_ns = now - start_time
        delta = mass - old_mass
        deltas.append((delta, wait_so_far_ns))
        old_mass = mass
    return deltas


def find_neutral_origin(sio, ser, pump, wait, mass_per_rev, rate, max_drift, eps, min_mass=30.0, max_mass=298.0):
    while True:
        start_mass = read_weight(sio, ser)
        sleep(10 + wait)
        masses = read_weights(sio, ser)
        drifts = [m - start_mass for m in masses]
        drift = average(drifts)
        log.debug(f'find_neutral_origin: mean drift={drift}g from start_mass={start_mass}g.')
        if drift < - max_drift:
            max_mass = start_mass
            target_mass = (min_mass + start_mass) / 2
        elif drift > max_drift:
            min_mass = start_mass
            target_mass = (start_mass + max_mass) / 2
        else:
            break
        set_to_weight(sio=sio,
                      ser=ser,
                      pump=pump,
                      target=target_mass,
                      wait=wait,
                      mass_per_rev=mass_per_rev,
                      rate=rate,
                      eps=eps)
    log.info(f'find_neutral_origin: Complete (absolute drift < {max_drift}). Neutral origin = {start_mass}g.')
    return start_mass


def calibrate_mass_per_rev(sio, ser, pump, wait, rate):
    revs = 20
    mass_per_revs = []
    for _ in range(10):
        start_mass = read_weight(sio, ser)
        turn_pump(pump, rate, revs, wait)
        end_mass = read_weight(sio, ser)
        mass_per_rev = (end_mass - start_mass) / revs
        mass_per_revs.append(mass_per_rev)
        revs *= -1
    mass_per_rev = statistics.mean(mass_per_revs)
    log.info(f'calibrate_mass_per_rev: mass_per_rev = {mass_per_rev}')
    return mass_per_rev


def test_set_to_weight(sio, ser, pump, wait, mass_per_rev, rate):
    origin = 150
    mn = 90
    set_to_weight(sio, ser, pump, origin, wait, mass_per_rev, rate)
    a = 0.5
    b = 1
    while a < (origin - mn):
        set_to_weight(sio, ser, pump, origin + a, wait, mass_per_rev, rate)
        set_to_weight(sio, ser, pump, origin - a, wait, mass_per_rev, rate)
        a, b = b, a + b

class Test(object):
    def __init__(self, rate, revs, pump, repeats, writer_container, result_file, wait_s, initial_mass, mass_per_rev, setting_rate):
        self.rate = rate
        self.revs = revs
        self.pump = pump
        self.repeats = repeats
        self.writer_container = writer_container
        self.result_file = result_file
        self.wait_s = wait_s
        self.initial_mass = initial_mass
        self.result = None
        self.default_result = {
            'pump':self.pump, 
            'revs':self.revs, 
            'rate':self.rate,
            'time':None,}
        self.mass_per_rev = mass_per_rev
        self.setting_rate = setting_rate

    @property
    def duration(self):
        return (60.0 * self.revs) / self.rate

    @property
    def forward(self):
        return 'G0 {}{} F{}'.format(self.pump, self.revs, self.rate)

    @property
    def back(self):
        return 'G0 {}-{} F{}'.format(self.pump, self.revs, self.rate)

    def __str__(self):
        return 'Test {} for {} revs at rate {} in {}s (result = {})'.format(t.pump, t.revs, t.rate, t.duration, t.result)

    __repr__ = __str__

    @property
    def result_writer(self):
        if not self.writer_container:
            log.debug('Preparing to write results to {}...'.format(self.result_file.name))
            titles = sorted(self.result.keys())
            # Move the default result columns to the start 
            for title in self.default_result.keys():
                titles.remove(title)
            titles = list(self.default_result.keys()) + titles
            writer = csv.DictWriter(self.result_file, titles)
            writer.writeheader()
            log.debug('prepared.')
            self.writer_container.append(writer)
        return self.writer_container[0]

    def run(self, sio, ser):
        self.result = dict(self.default_result)
        def reset():
            set_to_weight(sio=sio,
                          ser=ser,
                          pump=self.pump,
                          target=self.initial_mass,
                          wait=self.wait_s,
                          mass_per_rev=self.mass_per_rev,
                          rate=self.setting_rate)
        reset()
        for rep in range(self.repeats):
            reset()
            self.result['time'] = dt.utcnow().isoformat()
            start_weight = read_weight(sio, ser)
            for command, name in ((self.forward, 'F'), (self.back, 'R')):
            # for command, name in ((self.forward, 'F'),):
                weight_before = read_weight(sio, ser)
                # log.debug('sending "{}"'.format(command))
                printer.send(command)
                time.sleep(self.duration + self.wait_s)
                weight_after = read_weight(sio, ser)
                self.result['T{:03}_{}_before'.format(rep, name)] = weight_before
                self.result['T{:03}_{}_after'.format(rep, name)] = weight_after
                mn = min(weight_before, weight_after)
                mx = max(weight_before, weight_after)
                delta = weight_after - weight_before
                log.debug(f'test: {name}{self.revs}@{self.rate} rep {rep}/{self.repeats}: delta = {delta}')
                self.result['T{:03}_{}_n'.format(rep, name)] = mn
                self.result['T{:03}_{}_x'.format(rep, name)] = mx
                self.result['T{:03}_{}_d'.format(rep, name)] = delta
            end_weight = read_weight(sio, ser)
            self.result['T{:03}_drift'.format(rep)] = end_weight - start_weight
        self.result_writer.writerow(self.result)
        self.result_file.flush()

def generate_tests(n_repeats, max_duration, revs, rates, pumps, result_file, args):
    writer_container = []
    tests = [
        Test(
            rate=rate,
            revs=revs,
            pump=p,
            repeats=n_repeats,
            writer_container=writer_container,
            result_file=result_file,
            wait_s=args.wait,
            initial_mass=args.initial_mass,
            mass_per_rev=args.mass_per_rev,
            setting_rate=args.setting_rate,
        )
        for rate, revs, p in itertools.product(rates, revs, pumps)
    ]
    return list(filter(lambda t: t.duration <= max_duration, tests))

def estimate_runtime(tests):
    runtime = sum([2 * t.repeats * (t.duration + t.wait_s) for t in tests])
    formatted_time_remaining = datetime.timedelta(seconds=runtime)
    return formatted_time_remaining


log.info(' '.join(sys.argv))

parser = argparse.ArgumentParser(description='Test a pump. Write the results in CSV format to one or more files.')
parser.add_argument(
    '--broad', '-b',
    help='Run the broad test suite: Get the specified number of samples for each of a large range of volumes and rates.',
    type=int,
    default=10)
parser.add_argument(
    '--controller', '-c',
    help='Send pump move commands to a G-code interpreter connected to this serial port. This can be a file glob.',
    default='/dev/tty.usbmodem*')
parser.add_argument(
    '--deep', '-d',
    help='Run the deep test suite: Get the specified number of samples for each of a small range of small volumes.',
    type=int,
    default=0)
parser.add_argument(
    '--initial-mass', '-m',
    help='Pump this mass of material (decimal g) on to the top pan balance before starting each test (ie: before beginning to take samples with any given combination of pump revolutions and rate).',
    type=float,
    default=100)
parser.add_argument(
    '--fluid', '-f',
    help='Test the specified fluid. Adjusts test parameters to suit fluid rheology, etc.',
    choices=['water', 'S350'],
    default='water')
parser.add_argument(
    '--name', '-n',
    help='Tag the results files with this name.',
    default='unnamed')
parser.add_argument(
    '--pump', '-p',
    help='Test this pump',
    choices=['X', 'Y', 'Z'],
    default='Z')
parser.add_argument(
    '--result-path', '-r',
    help='Write the result files to this directory. The directory must exist.',
    default='/tmp')
parser.add_argument(
    '--skip',
    help='Skip this many tests',
    type=int,
    default=0)
parser.add_argument(
    '--test-origin', '-o',
    help='Test script functionality for setting the mass in the balance. Test passes if run completes without reported error.',
    action='store_true')
parser.add_argument(
    '--test-scope', '-s',
    help='Select the breadth and depth of the test parameter combinations, for various speed/completeness trade-offs.',
    choices=['full', 'short', 'verification'],
    default='full')
parser.add_argument(
    '--top-pan-balance', '-t',
    help='Read fluid mass measurements from a top pan balance connected to this serial port.',
    default='/dev/tty.usbserial')
parser.add_argument(
    '--wait', '-w',
    help='Wait this many seconds after the end of the pumping operation before taking a mass measurement (to allow the top pan balance to stabilise). Can be any decimal.',
    type=float,
    default=2.5)
parser.add_argument(
    '--calibrate-wait', '-W',
    help='Automatically calibrate wait time',
    type=bool,
    default=False)
parser.add_argument(
    '--mass-per-rev',
    help='Mass transported per revolution of the pump',
    type=float,
    default=-0.69
)
parser.add_argument(
    '--calibrate-mass-per-rev', '-M',
    help='Automatically calibrate mass per revolution',
    type=bool,
    default=False)
parser.add_argument(
    '--find-neutral-origin', '-N',
    help='Automatically find the mass reading where drift is least',
    type=bool,
    default=False)
parser.add_argument(
    '--setting-rate',
    help='RPM used when setting the mass of fluid on the balance.',
    type=float,
    default=100
)
args = parser.parse_args()

max_durations = {
    'full': 310.0,
    'short': 21.0,
    'verification': 21.0,
}

revs_and_rates = {
    'full': {
        'S350': {
            'broad': {
                # 'revs': (600, 320, 100, 32, 10),
                # 'rates': (1800, 1300, 1000, 560, 320, 100, 32, 10),
                'revs': (100, 50, 25, 12.5, 6.3, 3.1, 1.6),
                'rates': reversed([1000, 560, 320, 100, 32, 10, 3.2, 1]),
                # 'rates': reversed([320, 100, 32, 10]),
                # 'revs': (100,),
                # 'rates': (560,),
                # 'rates': (1000,),
                # 'rates': reversed([1000, 560,]),
            },
            'deep': {
                'revs': (300,),
                'rates': (320,),
            },
        },
        'water': {
            'broad': {
                'revs': (100, 50, 25, 12.5, 6.3, 3.1, 1.6),
                'rates': reversed([1000, 560, 320, 100, 32, 10, 3.2, 1]),
                # 'rates': (3000, 2400, 1800, 1300, 1000, 560, 320, 100, 32, 10, 3, 1),
            },
            'deep': {
                'revs': (1, 0.3, 0.1),
                'rates': (1000, 100, 10),
            },
        },
    },
    'short': {
        'S350': {
            'broad': {
                # 'revs': (100, 10),
                  'revs': (50,),
                # 'rates': (1800, 900, 100, 10),
                'rates': reversed((300, 100, 20)),
            },
            'deep': {
                'revs': (1, 0.3, 0.1),
                'rates': (100,),
            },
        },
        'water': {
            'broad': {
                'revs': (100, 10, 1),
                'rates': (3000, 1000, 100, 10),
            },
            'deep': {
                'revs': (1, 0.3, 0.1),
                'rates': (100,),
            },
        },
    },
    'verification': {
        'S350': {
            'broad': {
                'revs': (600, 320, 100, 32, 10),
                'rates': (1300, 1000, 560, 320, 100),
            },
            'deep': {
                'revs': (1, 0.3),
                'rates': (100,),
            },
        },
        'water': {
            'broad': {
                'revs': (600, 320, 100, 32, 10, 3, 1),
                'rates': (3000, 1800, 1000, 320, 100, 32, 10, 3, 1),
            },
            'deep': {
                'revs': (1, 0.3),
                'rates': (100,),
            },
        },
    },
}

broad_params = {
    'n_repeats': args.broad,
    'max_duration': max_durations[args.test_scope],
    'pumps': [args.pump]
}
broad_params.update(revs_and_rates[args.test_scope][args.fluid]['broad'])
deep_params = {
    'n_repeats': args.deep,
    'max_duration': 3600,
    'pumps': [args.pump]
}
deep_params.update(revs_and_rates[args.test_scope][args.fluid]['deep'])

outfile_name_format='pump-measure.{}.{{}}.{{}}.{}{{}}.{}.csv'.format(args.pump, (args.name + '.') if args.name else '', dt.utcnow().isoformat())

log.debug('opening serial port...')
with serial.Serial(
    port=args.top_pan_balance,
    baudrate=9600,
    timeout=0.5
) as ser:
    log.debug('done.')
    log.debug('creating IOWrapper...')
    with io.TextIOWrapper(
        io.BufferedReader(ser, 1),
        newline='\r',
        errors='backslashreplace'
    ) as sio:
        log.debug('done.')
        usb_modem_names = glob.glob(args.controller)
        assert len(usb_modem_names) > 0, "No Smoothieboard found. Try '--controller=<controller_port>'?"
        assert len(usb_modem_names) == 1, "More than one file matches. Can't tell which one is the Smoothieboard."
        printer_interface = usb_modem_names[0]
        log.debug('opening printer_interface = {} ...'.format(printer_interface))
        printer = printcore()
        # disable patching - printcore interface has changed and broken patched method. Hopefully we don't need it any more?
        #printer._send = MethodType(patched_send, printer)
        printer.connect(port=printer_interface, baud=115200)
        log.debug('done.')
        time.sleep(3)
        printer.send("G91")
        if args.calibrate_wait:
            log.info('Calibrating wait time...')
            wait_time = calibrate_wait(sio=sio,
                                       ser=ser,
                                       pump=args.pump,
                                       mass_per_rev=args.mass_per_rev,
                                       rate=args.setting_rate)
            log.info('Wait time is {}s'.format(wait_time))
            args.wait = wait_time
        if args.calibrate_mass_per_rev:
            log.info('Calibrating mass per revolution...')
            mass_per_rev = calibrate_mass_per_rev(sio=sio,
                                                  ser=ser,
                                                  pump=args.pump,
                                                  wait=args.wait,
                                                  rate=args.setting_rate)
            log.info('Mass per revolution is {}g'.format(mass_per_rev))
            args.mass_per_rev = mass_per_rev
        if args.find_neutral_origin:
            set_to_weight(sio=sio,
                          ser=ser,
                          pump=args.pump,
                          target=args.initial_mass,
                          wait=args.wait,
                          mass_per_rev=args.mass_per_rev,
                          rate=args.setting_rate)
            approx_neutral_origin = find_neutral_origin(sio=sio,
                                                        ser=ser,
                                                        pump=args.pump,
                                                        wait=args.wait,
                                                        mass_per_rev=args.mass_per_rev,
                                                        rate=args.setting_rate,
                                                        max_drift=0.03,
                                                        eps=0.5)
            args.initial_mass = find_neutral_origin(sio=sio,
                                                    ser=ser,
                                                    pump=args.pump,
                                                    wait=args.wait,
                                                    mass_per_rev=args.mass_per_rev,
                                                    rate=args.setting_rate,
                                                    max_drift=0.001,
                                                    eps=0.05,
                                                    min_mass=approx_neutral_origin * 0.9,
                                                    max_mass=approx_neutral_origin / 0.9)
        log.info('Starting tests...')
        # tests = []
        # if args.deep:
        #     tests.extend(generate_tests(args=args, result_file=sys.stdout, **deep_params))
        if args.test_origin:
            test_set_to_weight(sio, ser, args.pump, args.wait)
        for test_set_name, test_set_params in (('deep', deep_params), ('broad', broad_params)):
            if test_set_params['n_repeats']:
                result_file_name = os.path.join(args.result_path,
                                                outfile_name_format.format(args.fluid,
                                                                           args.test_scope,
                                                                           test_set_name))
                log.info(f'Opening {result_file_name} for results.')
                with open(result_file_name,'w') as result_file:
                    log.debug('generating {} tests...'.format(test_set_name))
                    tests = generate_tests(args=args, result_file=result_file, **test_set_params)
                    log.debug('done.')
                    log.info('starting {} tests ({} parameter combinations, expected runtime {})...'.format(test_set_name, len(tests), estimate_runtime(tests)))
                    for i, t in [(i, t) for i, t in enumerate(tests) if i >= args.skip]:
                        log.debug('starting test {} of {}, estimated remaining runtime {}: {}'.format(i+1, len(tests), estimate_runtime(tests[i:]), str(t)))
                        t.run(sio, ser)
                        log.debug('test {} of {} complete: \n{}'.format(i+1, len(tests), str(t)))
                    log.info('done.')
        while True:
            sleep(300)
            set_to_weight(target=args.initial_mass,
                          sio=sio,
                          ser=ser,
                          pump=args.pump,
                          wait=args.wait,
                          mass_per_rev=args.mass_per_rev,
                          rate=args.setting_rate)
        printer.disconnect()
